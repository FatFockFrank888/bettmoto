# Drift: Sheets, GitHub Actions, app, utlösare, hälsa

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

## 5. FAS 6 (GOOGLE SHEETS-BOKFÖRING, 2026-11-30)
- **Två separata Google Sheets** (inte en med flikar) - en för tennis, en för NBA - skapade i
  användarens Drive: "BettMoto – Tennis" och "BettMoto – NBA", båda med flikarna `Bets` (en rad
  per spel) och `Stats` (räknas automatiskt ur `Bets` med rena Sheets-formler, ingen extra kod).
- **En delad Apps Script-webhook** (inte två) tar emot både NEW_BET och GRADE och routar internt
  till rätt ark via payloadens `sport`-fält (`SpreadsheetApp.openById`) - enklare att underhålla
  än två separata deployningar. Koden ligger i `src/sheets_sync/apps_script/Code.gs`, deploy-steg
  i `SETUP.md` i samma mapp (ett engångsmoment användaren måste göra själv - Googles
  behörighetsgodkännande för en webbapp är inte något Claude ska klicka igenom).
- **Autentisering**: `WEBHOOK_SHARED_SECRET` (genererad, satt i `.env`) skickas i JSON-kroppen
  ("secret"-fältet) - INTE som HTTP-header, eftersom Apps Scripts `doPost(e)` inte exponerar
  godtyckliga request-headers (verifierat mot Googles egen issue-tracker/community, inte gissat).
- `webhook_sender.py` gör nu 2 POST-försök (samma retry-mönster som GET-hjälparna i net_utils.py)
  innan den ger upp, och `GRADE`-payloaden fick ett `sport`-fält (hämtat från den lokala DB-raden,
  aldrig gissat) så routingen fungerar även för graderingar.
- Interface/overlay/livescore-delen (hur botten visas/körs "live in action") designas och byggs
  stegvis i en separat omgång - INTE en del av Fas 6.

## 6. FAS 7 (GITHUB ACTIONS, OBEVAKAD DRIFT, 2026-11-30)
- **Publikt repo**: `FatFockFrank888/bettmoto` (måste vara publikt för garanterat gratis körning
  ofta nog - GitHub Actions gratisnivå är annars 2000 min/månad för privata repon, vilket ett
  30-minutersschema skulle spränga). Beslut godkänt av användaren explicit (botten måste köra
  även när hens dator är av/i viloläge, annars hade Windows Task Scheduler räckt).
- **Databasen committas ALDRIG till git** - den innehåller användarens riktiga bet-historia, och
  skulle då exponeras publikt. Persisteras istället via GitHub Actions' egen, PRIVATA cache
  (`actions/cache`, nyckel `bettmoto-db-<run_id>` + `restore-keys: bettmoto-db-`) mellan
  körningar. Enda undantaget som committas är en ofarlig tidsstämpel (`data/last_run.txt`) en
  gång/dag - håller schemat vid liv (GitHub pausar annars schema efter 60 dagars repo-inaktivitet).
- **Två workflows** (`.github/workflows/`), delad `concurrency`-grupp `bettmoto-run` (förhindrar
  att två körningar race:ar om samma cache-nyckel):
  - `live-and-grade.yml` - var 30 min (`7,37 * * * *`, offset från :00/:30 enligt GitHubs egen
    rekommendation mot köbildning) - kör `--mode live` sedan `--mode grade`.
  - `update-db.yml` - dagligen (`13 6 * * *`) - kör `--mode update-db`, committar heartbeat.
- Alla hemligheter (`BANKROLL_SEK`, `GOOGLE_SHEETS_WEBHOOK_URL`, `WEBHOOK_SHARED_SECRET`,
  `THE_ODDS_API_KEY`, `LIVE_TENNIS_API`, `STAT_API_KEY`) som krypterade GitHub Secrets.
  `ANTHROPIC_API_KEY` är INTE med (används inte av main.py, håller sig till FAS 1-beslutet).
- Live-verifierat end-to-end 2026-11-30: update-db-körning sparade riktig data i cachen (598 ATP +
  549 WTA-spelare, turneringsunderlag, NBA-ligasnitt), en efterföljande live-and-grade-körning
  läste tillbaka EXAKT samma data (`Cache hit`) och producerade samma analysresultat som en
  identisk lokal körning gjorde tidigare samma dag - cachen fungerar korrekt, inte bara teoretiskt.
- **Dokumenterad, accepterad risk**: GitHubs cache är "best effort" och kan i sällan
  förekommande fall (kräver 7 dagars total inaktivitet eller att 10GB-gränsen nås - orealistiskt
  vid 30-minutersschema och en ~350KB-stor databas) nollställas, vilket då skulle kunna ge en
  redan skickad match en ny NEW_BET-rad i Sheets. Låg sannolikhet, inte byggd bort denna omgång.

## 11. APP, DAGLIG SAMMANFATTNING, PÅLITLIG UTLÖSARE (2026-11-30)
- **Installerbar app (PWA)**: `web/manifest.webmanifest`, `web/sw.js` (nätet först, cache som
  reserv offline), ikoner i `web/icons/` (genereras av `scripts/make_icons.py`, committade).
  `site_export.py` kopierar dem och sätter ett unikt bygg-id i sw.js. Android: "Installera app"-
  knapp; iPhone: Safari -> Dela -> Lägg till på hemskärmen.
- **Daglig sammanfattning** (`src/notifications/daily_summary.py`, `--mode daily-summary`) skickas
  till Telegram i `update-db.yml` (06:13 UTC): gårdagens resultat, öppna spel, ROI, skuggspel, länk.
- **GitHubs schema är opålitligt för repot** (0 körningar första 10 h, därefter enstaka). Pålitlig
  utlösare: Apps Script `tick30`/`tick5` (tidsstyrda utlösare) -> `repository_dispatch`
  (`live-and-grade.yml` types [tick30], `poll-telegram.yml` types [tick5]). GitHubs schema ligger
  kvar som reserv. Live Tennis API skyddas av en dagsbudget i databasen (`LIVE_TENNIS_DAILY_BUDGET`
  = 90 < gratisgränsen 100) oavsett hur många körningar som startas.

## 14. DRIFTHÄLSA OCH DAGLIG UTLÖSARE (2026-11-30)
- `update-db.yml` startas nu också av Apps Script `tickDaily` (Day timer 07-08 svensk tid,
  `repository_dispatch` types [tick-daily]) - GitHubs schema är opålitligt. Morgonsammanfattningen
  skickas högst en gång per dygn (`daily_summary_YYYYMMDD` i app_settings).
- `src/notifications/health.py`: varje live-körning loggas (`run_log`, 200 senaste); systemfel
  (saknad regression, saknade skadelistor, STAT-API nere, >= 3 fel) larmas via Telegram, högst en
  gång per problemtyp och 6 h. Morgonsammanfattningen har en driftrad (körningar senaste dygnet).
- **Självläkning i live** (granskningsfynd): concurrency-gruppen `bettmoto-run` behåller bara EN
  väntande körning - en ny väntande ersätter den gamla, så en tick-daily-körning kan försvinna.
  Därför räknar `main._self_heal_before_live` om NBA-ligasnitt + regression om de saknas eller är
  äldre än 26 h, och live skickar morgonsammanfattningen som reserv efter 08:30 svensk tid (samma
  dygnsspärr, aldrig dubbelt).
- `line_snapshots`: när huvudlinjen flyttas ersätts den gamla OPEN-raden för samma match/marknad/
  sida (annars räknades samma utfall två gånger i modell mot marknad).
- Sajten: `sw.js` hämtar med `cache: "no-cache"` (förbi GitHub Pages max-age=600); direktlänkar
  `?sport=nba|tennis#spel|analys|bokforing|skugga`. Telegram-förslagen har en "📊 Analys"-länk dit.

