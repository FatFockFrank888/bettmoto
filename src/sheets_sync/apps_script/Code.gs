// BettMoto - Apps Script-router för Google Sheets-bokföring (FAS 6).
// Tar emot NEW_BET/GRADE-webhooks från main.py (src/sheets_sync/webhook_sender.py) och skriver
// till rätt kalkylblad (tennis eller NBA) beroende på payloadens "sport"-fält.
// Se SETUP.md i samma mapp för fullständiga deploy-steg.
//
// SHARED_SECRET nedan MÅSTE vara exakt samma värde som WEBHOOK_SHARED_SECRET i .env.
// Redan ifyllt med det värde Claude genererade och satte i .env - byt INTE ut det här utan att
// byta det i .env också, annars avvisas alla webhook-anrop (403).

const TENNIS_SHEET_ID = "1Broiw-tUy4sCJxi5ftYA5o_0yNfo-C806gW0Xg0RYrU";
const NBA_SHEET_ID = "1YuQwUC-8PrSOCl-IdrPCtJezb6mY1-fGJvxBWaOljJ8";
const SHARED_SECRET = "McqK23DhyEJh69mcQnXB187M0nQ_2Pe1856GoFitL80";

// Kolumnordning i "Bets"-fliken (båda arken, identisk struktur):
// A Tidsstämpel | B Match-ID | C Match | D Marknad | E Val | F Odds | G No-vig-sannolikhet |
// H Modell-sannolikhet | I Edge % | J Insats (SEK) | K Status | L Vinst/Förlust (SEK) |
// M Key factors | N Risk-flaggor | O Nyckel (intern, match_id|market|selection)
const KEY_COLUMN = 15; // O

function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return _json({ok: false, error: "no_body"});
    }
    const body = JSON.parse(e.postData.contents);

    // VIKTIGT (verifierat mot Google Apps Scripts egen dokumentation/issue-tracker): doPost(e)
    // exponerar INGA godtyckliga HTTP-headers - bara e.postData.contents och e.parameter (URL-
    // query-parametrar). Hemligheten måste därför skickas i JSON-kroppen, aldrig som header.
    if (body.secret !== SHARED_SECRET) {
      return _json({ok: false, error: "forbidden"});
    }

    const sheetId = body.sport === "nba" ? NBA_SHEET_ID : TENNIS_SHEET_ID;
    const ss = SpreadsheetApp.openById(sheetId);
    const betsSheet = ss.getSheetByName("Bets");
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

function _json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
