// BettMoto - Apps Script-router för Google Sheets-bokföring (FAS 6) + "Ta spelet"-relä
// (FAS: interface/overlay, 2026-11-30). Tar emot:
//   1. NEW_BET/GRADE-webhooks från main.py (src/sheets_sync/webhook_sender.py) - skriver till
//      rätt kalkylblad (tennis eller NBA) beroende på payloadens "sport"-fält.
//   2. TAKE_BET från sajtens "Ta spelet"-knapp (web/index.html) - egen, BEGRÄNSAD hemlighet
//      (TAKE_SECRET), eftersom sajten är publik (GitHub Pages) och vem som helst kan läsa dess
//      JS-källkod. Ett läckt TAKE_SECRET kan bara trigga en bekräftelse-signal - inget spel
//      skapas av det om det inte redan fanns som ett riktigt SUGGESTED-förslag lokalt hos boten
//      (se src/database/db_manager.py:confirm_suggested_match).
//   3. Telegrams EGEN webhook-callback (knapptryck på "✅ Ta spelet" i ett Telegram-meddelande) -
//      ingen secret finns i det formatet (Telegram äger payloaden), verifieras istället genom
//      att avsändarens Telegram-användar-id matchar TELEGRAM_CHAT_ID.
// Både (2) och (3) reläar VIDARE till GitHubs repository_dispatch, som triggar en OMEDELBAR
// GitHub Actions-körning (.github/workflows/bet-taken.yml) istället för att vänta på nästa
// schemalagda 30-minanderskörning - användaren bad uttryckligen om "nästan direkt".
//
// Se SETUP.md i samma mapp för fullständiga deploy-steg, INKLUSIVE:
//   - GITHUB_PAT måste sättas i Script Properties (INTE här i koden - en PAT i synlig kod skulle
//     kunna läsas av vem som helst med redigeringsåtkomst till scriptet).
//   - Telegrams webhook måste pekas hit en gång (setWebhook, se SETUP.md).
//
// SÄKERHET (ändrat 2026-11-30, etapp 3): hemligheterna ligger INTE längre i koden. Repot är
// publikt, så en hårdkodad SHARED_SECRET här kunde läsas av vem som helst - och webhook-URL:en
// finns i den publika sajten - vilket gjorde det möjligt att skriva falska rader i arken. Båda
// värdena läses nu ur Script Properties (Projektinställningar -> Script Properties), precis som
// GITHUB_PAT: SHARED_SECRET (= WEBHOOK_SHARED_SECRET i .env) och TAKE_SECRET (= TAKE_SECRET i
// .env). Saknas en egenskap avvisas alla anrop av den typen (fail closed). De gamla värdena som
// tidigare stod här finns kvar i git-historiken och är därför bytta.

const TENNIS_SHEET_ID = "1Broiw-tUy4sCJxi5ftYA5o_0yNfo-C806gW0Xg0RYrU";
const NBA_SHEET_ID = "1YuQwUC-8PrSOCl-IdrPCtJezb6mY1-fGJvxBWaOljJ8";
// Konsensusmotorn (2026-12-01): egna ark för NHL (+ NHL-props) och fotboll - kopior av NBA-arket.
const NHL_SHEET_ID = "1E63gzQ_n-38BNajZW_sXio05cj6s-enbbVa7-rPFkRg";
const FOOTBALL_SHEET_ID = "1QnTGUKtzXo5h8asrrn-17cRB2BQvclNbdHHwI6IZIJE";

// sport -> [ark, flik för dina spel, flik för modellens rekommendationer]. En okänd sport avvisas
// (förr hamnade allt som inte var NBA/props i tennisarket).
const ROUTES = {
  nba:      [NBA_SHEET_ID, "Bets", "Rekommenderade"],
  props:    [NBA_SHEET_ID, "Props", "PropsRekommenderade"],
  tennis:   [TENNIS_SHEET_ID, "Bets", "Rekommenderade"],
  nhl:      [NHL_SHEET_ID, "Bets", "Rekommenderade"],
  nhlprops: [NHL_SHEET_ID, "Props", "PropsRekommenderade"],
  soccer:   [FOOTBALL_SHEET_ID, "Bets", "Rekommenderade"],
};
const TELEGRAM_CHAT_ID = "8661720490";

function _prop(name) {
  const v = PropertiesService.getScriptProperties().getProperty(name);
  return v ? String(v) : null;
}
const GITHUB_REPO = "FatFockFrank888/bettmoto";

// Kolumnordning i "Bets"-fliken (båda arken, identisk struktur):
// A Tidsstämpel | B Match-ID | C Match | D Marknad | E Val | F Odds | G No-vig-sannolikhet |
// H Modell-sannolikhet | I Edge % | J Insats (SEK) | K Status | L Vinst/Förlust (SEK) |
// M Key factors | N Risk-flaggor | O Nyckel (intern, match_id|market|selection) |
// P Linje | Q Bolag | R Spelbar till   (etapp 3 - tillagda SIST så att O/K/L och Stats-formlerna
// inte flyttas)
const KEY_COLUMN = 15; // O
const BOOKMAKER_NAMES = {paf: "Paf", svenskaspel: "Svenska Spel", atg: "ATG"};

function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return _json({ok: false, error: "no_body"});
    }
    const body = JSON.parse(e.postData.contents);

    // Telegrams egen webhook-callback (knapptryck) - helt annan form, ingen secret.
    if (body.callback_query) {
      return _handleTelegramCallback(body.callback_query);
    }

    if (body.action === "TAKE_BET") {
      const takeSecret = _prop("TAKE_SECRET");
      if (!takeSecret || body.take_secret !== takeSecret) {
        return _json({ok: false, error: "forbidden"});
      }
      _dispatchBetTaken(body.sport, body.match_id, body.market, body.selection);
      return _json({ok: true});
    }

    // VIKTIGT (verifierat mot Google Apps Scripts egen dokumentation/issue-tracker): doPost(e)
    // exponerar INGA godtyckliga HTTP-headers - bara e.postData.contents och e.parameter (URL-
    // query-parametrar). Hemligheten måste därför skickas i JSON-kroppen, aldrig som header.
    const sharedSecret = _prop("SHARED_SECRET");
    if (!sharedSecret || body.secret !== sharedSecret) {
      return _json({ok: false, error: "forbidden"});
    }

    // Modellens bokföring (2026-12-01): ALLA rekommenderade spel, tagna eller inte, på en egen flik -
    // skild från användarens personliga bokföring ("Bets"). Se src/sheets_sync/suggestion_sync.py.
    const route = ROUTES[body.sport];
    if (!route) {
      return _json({ok: false, error: "unknown_sport"});
    }
    if (body.action === "SUGGESTION_UPSERT") {
      const recSheet = SpreadsheetApp.openById(route[0]).getSheetByName(route[2]);
      if (!recSheet) {
        return _json({ok: false, error: "recommended_sheet_not_found"});
      }
      return _json({ok: true, inserted: _upsertSuggestion(recSheet, body)});
    }

    // Player props bokförs på en egen flik "Props" i sin sports ark (NBA resp. NHL).
    const betsSheet = SpreadsheetApp.openById(route[0]).getSheetByName(route[1]);
    if (!betsSheet) {
      return _json({ok: false, error: "bets_sheet_not_found"});
    }

    if (body.action === "NEW_BET") {
      _appendNewBet(betsSheet, body);
      return _json({ok: true});
    }
    if (body.action === "GRADE") {
      const updated = _applyGrade(betsSheet, body);
      return _json({ok: true, updated: updated});
    }
    return _json({ok: false, error: "unknown_action"});
  } catch (err) {
    return _json({ok: false, error: String(err)});
  }
}

// Telegrams inline-knapp skickar callback_data som "<sport>:<match_id>|<market>|<selection>"
// (se src/notifications/telegram_sender.py:_take_callback_data - samma format, max 64 bytes).
function _handleTelegramCallback(cq) {
  const fromId = String((cq.from && cq.from.id) || "");
  if (fromId !== TELEGRAM_CHAT_ID) {
    return _json({ok: false, error: "forbidden"});   // inte boten-ägarens egen chatt
  }
  const data = String(cq.data || "");
  const sepIdx = data.indexOf(":");
  if (sepIdx < 0) {
    return _json({ok: false, error: "bad_callback_data"});
  }
  const sport = data.slice(0, sepIdx);
  const rest = data.slice(sepIdx + 1).split("|");
  if (rest.length !== 3) {
    return _json({ok: false, error: "bad_callback_data"});
  }
  _dispatchBetTaken(sport, rest[0], rest[1], rest[2]);
  _answerCallbackQuery(cq.id, "Taget - bokförs nu...");
  return _json({ok: true});
}

function _answerCallbackQuery(callbackQueryId, text) {
  const token = PropertiesService.getScriptProperties().getProperty("TELEGRAM_BOT_TOKEN");
  if (!token) return;   // inte satt - knappens "laddar"-snurra försvinner bara lite senare
  UrlFetchApp.fetch("https://api.telegram.org/bot" + token + "/answerCallbackQuery", {
    method: "post", contentType: "application/json", muteHttpExceptions: true,
    payload: JSON.stringify({callback_query_id: callbackQueryId, text: text}),
  });
}

// Triggar en OMEDELBAR GitHub Actions-körning (.github/workflows/bet-taken.yml) istället för att
// vänta på nästa schemalagda körning - kräver en GitHub Personal Access Token i Script Properties
// (GITHUB_PAT), satt av användaren själv (SETUP.md) - ALDRIG hårdkodad här i koden.
function _dispatchBetTaken(sport, matchId, market, selection) {
  const pat = PropertiesService.getScriptProperties().getProperty("GITHUB_PAT");
  if (!pat) {
    throw new Error("GITHUB_PAT saknas i Script Properties - se SETUP.md.");
  }
  UrlFetchApp.fetch("https://api.github.com/repos/" + GITHUB_REPO + "/dispatches", {
    method: "post",
    contentType: "application/json",
    headers: {Authorization: "Bearer " + pat, Accept: "application/vnd.github+json"},
    muteHttpExceptions: true,
    payload: JSON.stringify({
      event_type: "bet_taken",
      client_payload: {sport: sport, match_id: matchId, market: market, selection: selection},
    }),
  });
}

// PÅLITLIG UTLÖSARE (2026-11-30): GitHubs eget schema visade sig opålitligt för det här repot
// (inga schemalagda körningar alls de första 10 timmarna, därefter enstaka). Två tidsstyrda
// Apps Script-utlösare (Triggers -> Add trigger, se SETUP.md) startar körningarna i stället via
// repository_dispatch - Google kör dem garanterat, gratis, med samma GITHUB_PAT som "Ta spelet".
//   tick30: var 30:e minut -> live-and-grade.yml (analys, rättning, sajt)
//   tick5:  var 5:e minut  -> poll-telegram.yml (Telegram-knapptryck)
//   tickDaily: en gång per dygn (07-08 svensk tid) -> update-db.yml (spelarstatistik, NBA-regression,
//              morgonsammanfattning i Telegram) - samma skäl: GitHubs schema är opålitligt.
function tick30() { _dispatchEvent("tick30", {}); }
function tick5() { _dispatchEvent("tick5", {}); }
function tickDaily() { _dispatchEvent("tick-daily", {}); }

// Tre försök med paus: Google svarar ibland tillfälligt "server error occurred while reading from
// storage" när skriptegenskaperna läses (sett live 2026-11-30) - för tickDaily skulle ett enda sådant
// fel annars betyda en missad dag.
function _dispatchEvent(eventType, payload) {
  let lastErr = null;
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const pat = PropertiesService.getScriptProperties().getProperty("GITHUB_PAT");
      if (!pat) {
        throw new Error("GITHUB_PAT saknas i Script Properties - se SETUP.md.");
      }
      const resp = UrlFetchApp.fetch("https://api.github.com/repos/" + GITHUB_REPO + "/dispatches", {
        method: "post",
        contentType: "application/json",
        headers: {Authorization: "Bearer " + pat, Accept: "application/vnd.github+json"},
        muteHttpExceptions: true,
        payload: JSON.stringify({event_type: eventType, client_payload: payload}),
      });
      if (resp.getResponseCode() === 204) {
        return;
      }
      lastErr = new Error("GitHub dispatch " + eventType + " svarade " + resp.getResponseCode() + ": " + resp.getContentText());
    } catch (err) {
      lastErr = err;
    }
    Utilities.sleep(3000 * attempt);
  }
  throw lastErr;
}

function _rowKey(matchId, market, selection) {
  return matchId + "|" + market + "|" + selection;
}

function _appendNewBet(sheet, body) {
  const key = _rowKey(body.match_id, body.market, body.selection);
  sheet.appendRow([
    new Date(), body.match_id, body.match, body.market, body.selection,
    body.odds, body.no_vig_prob, body.model_prob, body.edge_pct, body.stake_sek,
    "PENDING", "", (body.key_factors || []).join(" | "), (body.risk_flags || []).join(" | "),
    key,
    body.line != null ? body.line : "",
    BOOKMAKER_NAMES[body.bookmaker] || body.bookmaker || "",
    body.min_odds != null ? body.min_odds : "",
  ]);
}

// Linjär sökning i nyckelkolumnen - acceptabelt för betting-volymen BettMoto hanterar (STEALTH-
// PROTOKOLLET begränsar till ett fåtal spel per dag), inte byggt för tusentals rader.
function _applyGrade(sheet, body) {
  const key = _rowKey(body.match_id, body.market, body.selection);
  const lastRow = sheet.getLastRow();
  if (lastRow < 2) return false;
  const keys = sheet.getRange(2, KEY_COLUMN, lastRow - 1, 1).getValues();
  for (let i = 0; i < keys.length; i++) {
    if (keys[i][0] === key) {
      const row = i + 2;
      sheet.getRange(row, 11).setValue(body.status);                               // K: Status
      sheet.getRange(row, 12).setValue(body.profit_sek != null ? body.profit_sek : ""); // L: Vinst/Förlust
      return true;
    }
  }
  return false; // ingen matchande rad hittad - main.py/grader.py loggar redan detta lokalt
}

// Kolumnerna A-R är exakt desamma som i "Bets" (översiktens formler återanvänds), plus S-U.
// Finns nyckeln (kolumn O) redan uppdateras raden, annars läggs den till. Returnerar true vid ny rad.
function _upsertSuggestion(sheet, body) {
  const key = _rowKey(body.match_id, body.market, body.selection);
  const created = body.created_at ? new Date(body.created_at) : new Date();
  const start = body.start_time ? new Date(body.start_time) : "";
  const row = [
    created, body.match_id, body.match, body.market, body.selection,
    body.odds, body.no_vig_prob, body.model_prob, body.edge_pct, body.stake_sek,
    body.status || "PENDING", body.profit_sek != null ? body.profit_sek : "",
    (body.key_factors || []).join(" | "), (body.risk_flags || []).join(" | "), key,
    body.line != null ? body.line : "", BOOKMAKER_NAMES[body.bookmaker] || body.bookmaker || "",
    body.min_odds != null ? body.min_odds : "", body.taken || "", body.reason || "", start,
  ];
  const found = sheet.getRange("O:O").createTextFinder(key).matchEntireCell(true).findNext();
  if (found) {
    sheet.getRange(found.getRow(), 1, 1, row.length).setValues([row]);
    return false;
  }
  sheet.appendRow(row);
  return true;
}

function _json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
