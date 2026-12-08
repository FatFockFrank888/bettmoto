# Odds (Kambi), Ta spelet, indragning, två bokföringar

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

## 7. ODDSKÄLLA: KAMBI (PAF/SVENSKA SPEL/ATG), INTE THE ODDS API (2026-11-30)
- Användarens tre bokmakare - Paf, Svenska Spel, ATG - körs ALLA på Kambis plattform (verifierat
  mot oberoende branschkällor, inte gissat). The Odds API innehöll INGEN av dem (verifierat live:
  25 bokmakare i ett riktigt NBA-svar, ingen av de tre) - `src/data_fetchers/odds_fetcher.py` är
  därför helt borttagen och ersatt av `src/data_fetchers/kambi_odds.py`.
- Kambis öppna listView/betoffer-flöde kräver ingen nyckel, inga krediter - samma JSON som
  bolagens egna sajter använder. Bas-URL:er och offering-koder (`paf`, `atg`, `svenskaspel`)
  återanvända och verifierade mot användarens andra, redan fungerande projekt (propsbot).
  NBA-moneyline heter "Moneyline - Including Overtime", tennis-h2h heter "Match Odds" - spread/
  total-marknader har flera alternativa linjer per match, bara den taggad `MAIN_LINE` är rätt.
- Devigging sker ENDAST över de 1-3 bolag som faktiskt har matchen (aldrig ett pris från ett
  bolag som inte erbjuder spelet).
- **FAS: interface/overlay/livescore** (under uppbyggnad, egen omgång): `src/data_fetchers/
  espn_fetcher.py` fick en ny `fetch_live_scores` (ESPN:s scoreboard har redan score/period/
  klocka - användes bara inte förut) och NBA-lag-logotyper löses via ESPN:s CDN
  (`a.espncdn.com/i/teamlogos/nba/500/{abbr}.png`, verifierat). Tennis saknar klubbemblem -
  landsflaggor planerade istället. "Skuggspel" = REJECT_LOW_EDGE-spel spåras separat för
  jämförelse, skickas aldrig live (bekräftat med användaren).
- **Telegram** (`TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` i `.env`) satt upp och live-verifierad
  2026-11-30 - en ny bot (inte återanvänd från propsbot/nhl-propsbot, som använder ntfy, inte
  Telegram). Själva push-logiken (vad som skickas, när) är INTE byggd än - bara kopplingen.

## 8. "TA SPELET" (2026-11-30)
- Ett PASS-beslut skickas INTE längre direkt till Sheets. Det lagras lokalt som
  status='SUGGESTED' och pushas som ett FÖRSLAG via Telegram (ny "✅ Ta spelet"-knapp,
  `src/notifications/telegram_sender.py`) och visas likadant på sajten.
- Knapptryck (sajt ELLER Telegram) → Apps Script (`Code.gs`, nu ett relä för BÅDA källorna) →
  GitHubs `repository_dispatch` → en OMEDELBAR GitHub Actions-körning
  (`.github/workflows/bet-taken.yml`, `--mode process-taken`) bekräftar lokalt (SUGGESTED ->
  PENDING) och publicerar FÖRST DÅ till Sheets, med de odds/edge/key_factors som gällde när
  förslaget skapades (sparade i nya kolumner `key_factors_json`/`risk_flags_json`).
  Användaren bad uttryckligen om "nästan direkt", inte nästa schemalagda 30-minanderskörning.
- Sajtens knapp skyddas av en EGEN, begränsad hemlighet (`TAKE_SECRET`, inte
  `WEBHOOK_SHARED_SECRET`) - sajten är publik (GitHub Pages), så dess JS-källkod kan läsas av
  vem som helst. Ett läckt `TAKE_SECRET` kan bara bekräfta ett spel som redan var ett RIKTIGT
  SUGGESTED-förslag (`db_manager.confirm_suggested_match` är ett no-op annars) - aldrig skapa
  ett påhittat spel.
- Apps Script behöver nu även: en GitHub Personal Access Token (Script Properties, `GITHUB_PAT`
  - ALDRIG i själva `Code.gs`-koden) för att trigga `repository_dispatch`. Nya GitHub Secrets:
  `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TAKE_SECRET`.
- GitHub Pages är påslaget (källa: GitHub Actions) - sajten publiceras av `live-and-grade.yml`,
  `bet-taken.yml` OCH `poll-telegram.yml` efter varje körning. **VIKTIGT (lärdom)**: `deploy-pages`
  måste köras i ett EGET jobb (`needs: <build-jobbet>`), inte i samma jobb som
  `upload-pages-artifact` - i samma jobb gav det alltid "Found 0 artifact(s)" (verifierat live
  2026-11-30 på tre olika körningar, inte en engångsmiss).
- **Telegrams egen webhook fungerar INTE pålitligt mot Apps Script** (verifierat live 2026-11-30,
  mot både en gammal och en helt färsk, korrekt deployad URL): `doPost(e)` svarar ALLTID med en
  302-omdirigering, och Telegrams webhook-leverans följer inte omdirigeringar
  (`getWebhookInfo` → "Wrong response from the webhook: 302 Found"). Löst med POLLING istället
  (`poll-telegram.yml`, var 5:e minut, `src/notifications/telegram_sender.py:poll_callback_queries`,
  offset sparat i ny `app_settings`-tabell) - Telegrams webhook är avstängd (`deleteWebhook`
  körd). Sajtens "Ta spelet"-knapp (webbläsarens `fetch()`) påverkas INTE av detta och förblir
  nästan direkt via `repository_dispatch` (`bet-taken.yml`) - bara Telegram-kanalen är polling.

## 18. INDRAGNING AV FÖRSLAG (2026-11-30)
- Ett förslag (SUGGESTED) kunde tas ända till matchstart även när nyare analyser inte längre
  stod för det. Nu prövar varje live-körning matchens öppna förslag
  (`src/agents/suggestion_review.py`, `main._review_open_suggestions`) och drar tillbaka
  (status WITHDRAWN + `withdraw_reason`, Telegram-besked) vid: matchspärr (anomali på huvudlinje,
  osäker rotationsspelare, rotationsspelare borta utan mätbar data), linjen/matchen borta hos
  bolagen (bara när Kambi-hämtningen i sig lyckades), eller edge < 1.5 % (hysteres mot 3.2 %-golvet).
- Dataavbrott drar aldrig tillbaka något. Tagna spel (PENDING) rörs aldrig. "Ta spelet" på ett
  indraget förslag avvisas (`confirm_and_publish` -> WITHDRAWN, eget svar i Telegram/sajtflödet).
  Ett indraget förslag räknas fortfarande i "ett spel per match och dimension" - inget nytt förslag
  i samma dimension (undviker förslag/indragning om vartannat).

- **Ändrat 2026-12-08 (användarens beslut):** 68 % av fotbollsförslagen drogs tillbaka (79 av 116) och de indragna
  gick lika bra som resten (+13 % ROI) - indragningen sparade inget men gav pling. Nu dras ett förslag tillbaka
  BARA när oddset sjunkit under förslagets "spelbar till" (`min_odds`) eller linjen är borta (konsensus: två
  körningar i rad). Matchspärr, anomali, edge under golvet och oenighet mellan källor stoppar bara NYA förslag.
  Indragningsbeskedet i Telegram skickas tyst (`send_text(..., silent=True)`, ingen vibration/ljud).
  Konsensusförslagens CLV mot Pinnacles stängning räknas i `site_export._consensus_clvs` och visas i
  "Modellen"-bokföringen (`recommended_ledger.clv_*`).

## 21. TVÅ BOKFÖRINGAR: DINA SPEL OCH MODELLENS (2026-12-01)
- Användaren: tagna spel = personlig bokföring; ALLA rekommenderade spel (tagna eller inte) = hur
  modellen presterar. Ej tagna (EXPIRED) och indragna (WITHDRAWN) förslag rättas därför också,
  hypotetiskt (`hypo_status`/`hypo_profit_sek`, förslagets insats och odds) - aldrig som riktiga
  pengar (`src/suggestion_ledger.py`; grader.py + props/grader.py).
- Sheets: "Bets"/"Översikt" (+ "Props"/"Props-översikt") = personligt. "Rekommenderade" +
  "Modell-översikt" (+ "PropsRekommenderade"/"Props-modell") = modellen, samma kolumner A-R som
  Bets + S Tagen?/T Skäl/U Matchstart, och en tabell Tagna/Ej tagna/Indragna. Synk via
  Apps Script-action SUGGESTION_UPSERT (`src/sheets_sync/suggestion_sync.py`) vid varje rättning;
  läget sparas i `sheet_sync` -> bara ändrade rader skickas, misslyckade tas nästa körning.
- Sajt: "Bokföring" = dina spel; ny flik "Modellen" = alla rekommendationer + uppdelning +
  modell mot marknad.

