# BettMoto – Kvantitativ sportanalys- och bettingmotor (ATP/WTA Tennis + NBA)

Produktionsklar motor. Inga halvmesyrer, inga TODO-platshållare, noll gissningar.
Byggs fasvis (FAS 1–7); varje fas verifieras innan nästa påbörjas.

## 1. NOLL-HALLUCINATION
Om statistik, odds, biometri eller skadestatus saknas efter att alla datakällor sökts igenom:
logga felet och avbryt analysen (`RETURN NULL`). Gissa ALDRIG.

## 2. STRATEGI OCH RISK (STEALTH-PROTOKOLLET BORTTAGET 2026-12-01 - användarens uttryckliga beslut)
- **Bakgrund**: egna modeller slog INTE den skarpa stängningen i någon studie (fotboll, tennis, NBA-props -
  avsnitt 24-26 + modell mot marknad). Det mätbara värdet ligger i att Kambi (Paf/Svenska Spel/ATG m.fl.)
  är långsammare än skarpa marknader: propsbotens fotbollssidor (1X2/AH/totaler, 5-15 nov 2026) gav
  CLV +4.15 % mot Pinnacles stängning på 104 riktiga spel (87 % slog stängningen) och +1.87 % på 809
  skuggspel. Användaren tog därför bort stealth-förbuden: CLV/skarp referens, props och sidomarknader är
  TILLÅTNA. Kontobegränsning är en känd, accepterad risk (hanteras praktiskt, se avsnitt 27).
- **Kvar (riskhantering, inte stealth)**: 0.20 Fractional Kelly, max 2.5 % av bankrullen per spel,
  avrundning `max(100, round(stake / 50) * 50)`; devig av ALLA odds före jämförelse (multiplikativ för
  tvåvägs, Shin/power för trevägs där det skrivs). Sannolikheter ur ett FÅTAL säkra källor - en källa
  som avviker kraftigt från de andra = datafel, inget spel (ersätter det gamla 11 %-taket).
- Edge-golv och övriga trösklar sätts i den nya beslutsmotorn (avsnitt 27) och kan sänkas; koden
  använder tills vidare de gamla värdena (3.2-11 %) tills motorn är byggd.

## 3. AGENT-ORKESTRERING (BESLUT 2026-11-30: GRATIS, INGET ANTHROPIC API I DRIFT)
Ursprunglig master-spec krävde att Agent 1 och Agent 3 anropar Anthropic API (Haiku/Opus) live under
drift. Användaren beslutade uttryckligen att det INTE ska kosta något löpande (Claude-prenumerationen
täcker INTE API-anrop från ett fristående skript - separat, token-baserad fakturering). Agent 1 och
Agent 3 är därför byggda som GRATIS, deterministisk Python-logik (regelbaserad klassificering
respektive matematiska trösklar), INTE som levande LLM-anrop. Gäller tills vidare - återinför bara
om användaren uttryckligen ber om det och förstår den löpande kostnaden (se [[project_bettmoto_phases]]
i Claudes minne för bakgrund/uppskattad kostnad).

| Agent | Implementation | Roll |
|---|---|---|
| Agent 1 | `src/agents/injury_classifier.py` (regelbaserad, gratis) | Extraherar och strukturerar skade-/nyhetsdata från ESPN och RSS till strikt JSON - nyckelords-/mönstermatchning, ingen LLM |
| Agent 2 | Claude Code (den här sessionen, täckt av befintlig prenumeration) | Skriver och underhåller Python-kod, SQLite-databas och Google Apps Script |
| Agent 3 | Deterministisk Python (Fas 5, matematiska modeller + trösklar) | Slutgiltig sannolikhetsbedömning: väger modellens matematiska utfall mot kvalitativa skadefaktorer via regler, genererar besluts-JSON - ingen LLM |

(Den ursprungliga Anthropic API-baserade varianten av Agent 1, `src/agents/haiku_cleaner.py`, är
borttagen ur projektet - ingen git-historik finns att återställa den ur. Be Claude bygga om den från
master-specen om du vill återaktivera en LLM-baserad Agent 1/3 mot en känd löpande kostnad.)

## 4. KODSTANDARD, TIDSZONER & API-BUDGET
- Python 3.11+, strikt typning (`typing`), pydantic v2 för all JSON-validering,
  rapidfuzz (>= 88 % likhet) för SPELARnamnmatchning, SQLite (`data/betting_engine.db`).
  (Turneringsnamn i `tournament_surface.py` använder en lägre tröskel, 85%, eftersom sponsorprefix
  varierar år till år - med en separat sifferkrock-spärr som skydd, se den modulens docstring.)
- All datum- och tidshantering strikt i **UTC** (`datetime.now(timezone.utc)`). Hämta matcher i ett
  rullande **36-timmarsfönster** framåt så att NBA-nattmatcher (US Eastern Time) aldrig tappas vid dygnsbrytning.
  Enda dokumenterade undantaget: STAT-API:s `day`-fält (NBA back-to-back-jämförelse) är ET-baserat,
  inte UTC (verifierat live 2026-11-30, hittat av ett kontrollpass - se `main.py:_nba_game_day`).
  UTC konverteras till ET ENDAST för den jämförelsen, aldrig för lagring eller annan logik.
- Cacha odds i SQLite i minst 60 min för att spara krediter på The Odds API (500 req/mån).
- **Tennis-underlag (surface) för kommande matcher** (löst 2026-11-30, ESPN saknar fältet helt):
  lager 1 = Live Tennis API (livetennisapi.com, `LIVE_TENNIS_API` i `.env`, GRATIS Free-nivå:
  100 anrop/dag, 30/min, inget kreditkort), ger surface OCH best-of direkt per match; lager 2 =
  turneringsunderlag härlett ur Sackmanns historiska data (`src/utils/tournament_surface.py`,
  sparas i `tournament_surfaces`-tabellen av `--mode update-db`). Ingen gissning i något lager -
  en match utan träff i något lager hoppas över.
- **NBA pace/ORtg/DRtg** (löst 2026-11-30, ESPN:s gratis lagstatistik saknar fälten helt): STAT-API
  (stat-api.com, `STAT_API_KEY` i `.env`, gratis - verifierat live att per-match-filtrerade anrop
  inte träffas av "5 raders smakprov"-spärren). `src/data_fetchers/stat_api_nba.py` hämtar
  `game_team_stats` per match (ett anrop per match, ingen bulk-väg finns) och bygger
  pace_last10/pace_season (senaste 30 matcherna som säsongs-baslinje, en dokumenterad förenkling)
  samt lagets ortg/drtg. Liga-snitt beräknas ur ett RIKTIGT stickprov nyligen spelade matcher
  (`--mode update-db`, sparas i `nba_league_averages`-tabellen), inte en hårdkodad konstant.
  Kvarstående, medveten förenkling: spelartillgänglighet hanteras bara kvalitativt (riskflaggor),
  inte den kvantitativa marginal-justeringen i `nba_model.py` - se main.py:s moduldocstring.
  Kontrollpass 2026-11-30 (NBA-bygget, efter 181/181 gröna tester) hittade och fixade: STAT-API:s
  ET-baserade `day`-fält (ovan), `mode_update_db` som kunde krascha hela körningen på ett trasigt
  STAT-svar, onödigt dubbelarbete/saknad cache mellan matcher i samma slate (båda fixade), samt att
  injury_classifier.py:s spelarnamn i praktiken aldrig matchar NBA:s lagnamn (flaggat i main.py:s
  moduldocstring, inte fixat - kräver en spelare->lag-mappning). 191/191 tester gröna efter fix.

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

## 9. ETAPP 3: ALLA MARKNADER + ALT-LINJER, ANALYS, BOKFÖRING, SKUGGSPEL (2026-11-30)
- `kambi_odds.find_lines` läser ALLA linjer för h2h/spreads/totals (huvud + alt) - kriterier
  verifierade live: tennis spreads "Game Handicap", totals "Total Games" (NBA se sektion 7). Devig
  per bolag OCH linje; en betOffer med ett avstängt utfall (SUSPENDED, odds saknas - sett live på
  en huvudlinje) hoppas över. NBA-alt-linjer publiceras först närmare matchstart.
- Modeller: NBA `side_spread_probs`/`total_probs` (push-korrekt på heltalslinjer, kontinuitets-
  korrigerat); tennis `src/models/tennis_lines.py` = EXAKT games-fördelning (DP), kalibrerad så att
  matchvinsten = modellens blandade h2h-sannolikhet. Verifierat mot oberoende rekursion + MC.
- `model_prob` är villkorad på ej push; "spelbar till" = 1.032 / model_prob.
- `src/agents/bet_selector.py`: högst ETT spel per match och dimension (sida = h2h/spreads,
  total = totals), högst edge vinner; alt-linjer bara om model_prob i [0.20, 0.80];
  REJECT_ANOMALY på NÅGON huvudlinje -> inget riktigt spel i hela matchen (skärpt efter
  live-torrkörning: NBA-modellen avvek 20-40 % från marknaden i flera matcher).
- Skuggspel = bästa REJECT_LOW_EDGE med edge > 0 per dimension, status SHADOW, nominellt 100 kr,
  graderas lokalt, aldrig Telegram/Sheets. Ej tagna förslag -> EXPIRED vid matchstart;
  "Ta spelet" efter start avvisas.
- Grader: spreads/totals (NBA slutpoäng inkl. OT; tennis games ur linescores, tiebreak-set = 7-6),
  exakt på linjen -> VOID. Webhook-svar `{ok:false}` räknas nu som misslyckat (Apps Script svarar
  alltid 200).
- Sajt: flikar Spel/Analys/Bokföring/Skuggspel; analysserier (senaste 10 mot exakt linjen) är
  BESKRIVANDE, används aldrig av modellen. Tennis match_name = "A – B" (ESPN:s event-namn är
  turneringen).
- **SÄKERHET**: `Code.gs` läser nu SHARED_SECRET/TAKE_SECRET ur Script Properties - de gamla
  hårdkodade värdena ligger i den publika git-historiken och måste roteras
  (`scripts/rotate_secrets.py`, ordning i SETUP.md). Sheets har nya kolumner P Linje, Q Bolag,
  R Spelbar till.

## 10. NBA-MODELLEN: SKADOR + REGRESSION MOT LIGASNITTET + UPPMÄTT SPRIDNING (2026-11-30)
- **Skador** (`src/models/nba_injuries.py`): lagets ORtg/DRtg med/utan frånvarande spelare i samma
  30-matchersurval (gemensam OLS), justering bara för andelen av urvalet han spelade; varje
  spelares effekt krymps mot 0 med prior = uppmätt sann spridning mellan hela lag. Källor: ESPN
  (primär, id + återkomstdatum) + Basketball-Reference (andra källa, verifierad live; riskflaggor,
  ersätter ESPN om den faller). Rotationsspelare (>= 20 min) borta utan mätbar data -> matchen
  hoppas över; osäker rotationsspelare -> inget riktigt spel, bara skuggspel.
- **Regression mot ligasnittet** (`src/models/nba_regression.py`): empirisk Bayes ur alla 30 lag,
  skattas dagligen i `--mode update-db` (krympfaktor ~0.68 ORtg / 0.58 DRtg vid 24 matcher).
  Utan sparad regression hoppas NBA över i live (råa tidiga snitt är bevisat felkalibrerade).
- **Uppmätt felspridning** (`src/backtest/nba_walkforward.py`, rapport `scripts/nba_backtest.py`):
  walk-forward på säsongens matcher gav marginal-SD 14.5 och total-SD 19.2 (inte 11.5/13.5) -
  sparas dagligen och används i live. Backtest 232 matcher: log-loss 0.662 -> 0.633, Brier
  0.230 -> 0.222 med regression.
- STAT-API:s `game_team_stats` sparas permanent (`nba_game_team_stats`) - varje match hämtas en gång.
  STAT-API:s skade-/spelartabeller kräver betalnivå; NBA.com och Statshub blockerar (403).
  Nyhetsflödets X-konto är `@UnderdogNBA`.

- **Totaler** (utredning 2026-11-30): ligans nivå har ändrats under säsongen (pace 103.7 -> 97.5,
  snittotal 228 -> 220). Live använde lagens 30-matchers-pace mot ett NUVARANDE ligasnitt som
  nämnare (blåste upp totalen) - nu används ligasnittet över SAMMA urval (`sample_pace`/
  `sample_ortg` i `nba_regression`), exakt som det validerade backtestet. En "ligenivå"-justering
  (`src/models/nba_era.py`) testades i backtestet och gjorde totalerna SÄMRE - används inte i drift.
  Modellens total slår knappt en naiv gissning (RMSE 19.17 mot 19.25) -> `main.NBA_TOTALS_LIVE =
  False`: NBA-totaler blir bara skuggspel tills skuggbokföringen visar positivt resultat.
- **GitHub-schemat** hade aldrig startat (nytt repo) - omregistrerat genom att ändra workflow-
  filerna (commit 8fb45f1), första schemalagda körningen 13:16 UTC samma dag.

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

## 12. MODELL MOT MARKNAD (2026-11-30)
- Varje analyserad matchs HUVUDLINJER (sida a / Över, ett utfall per linje) sparas i
  `line_snapshots` med modellens och marknadens sannolikhet - senaste värdet FÖRE start, frusna
  efter start. Grader rättar dem (`graded_snapshots`). `site_export.model_vs_market` jämför
  log-loss/Brier på samma utfall + standardfel för skillnaden ("Modellen bättre" först när
  fördelen > 2 SE). Visas under Bokföring och i den dagliga Telegram-sammanfattningen. Detta är det
  snabba beviset (hundratals linjer/vecka) för om modellen slår marknaden, inte de få lagda spelen.

## 13. TENNIS: DAGSFORM I GAMES-MODELLEN (2026-11-30, validerad före säsongsstart)
- Walk-forward mot ~2 400 riktiga Sackmann-matcher (`src/backtest/tennis_lines_backtest.py`):
  den rena i.i.d.-modellen gav 45.5 % tresetare (verkligt 34 %), 10.4 games/set (9.9) och därmed
  1.8-2.7 games för hög total. Rättat med DAGSFORM: styrkeskillnaden varierar per match,
  x ~ N(0, form_sd), Gauss-Hermite 7 noder, matchvinsten kalibreras fortfarande exakt mot h2h.
- `tennis_lines.TOUR_FORM_SD = {"atp": 0.0502, "wta": 0.0423}` - skattat på äldre halvan,
  validerat på nyare: alla strikt korrekta mått bättre (se modulkommentaren). En sänkning av
  serve-sannolikheterna testades först och förkastades. main.py använder TOUR_FORM_SD[tur].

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

## 15. ETAPP 4: MATCHVY, LIVESCORE, SKÄL PER SKUGGSPEL (2026-11-30)
- **Matchvy** (tryck på en livescore-match eller "📊 Matchvy" på ett spelkort, direktlänk `?match=<id>`):
  NBA hämtar ESPN:s `summary?event=<id>` DIREKT i webbläsaren (öppen CORS `*`, max-age 2 s,
  verifierat live) - perioder, lagstatistik, box score per spelare, matchens bästa; före match
  säsongssnitt, skador, senaste fem, inbördes. Uppdateras var 30:e s medan matchen pågår. Tennis:
  ESPN har INGEN matchstatistik (summary ger 400, competitor.statistics tom - verifierat), så
  vyn visar set-games ur livescoren + spelarprofil ur vår egen databas (Elo per underlag,
  serve/retur, form), fuzzy-matchad (>= 88 %), okänd spelare = inga värden.
- **Livescore**: pågående, kommande (<= 24 h) och avslutade (start inom 9 h, hopfällda); skannar
  igår/idag/imorgon. Tennis: bara matcher vi har spel/skuggspel på (ESPN listar hela turnerings-
  veckan) och vunna set räknas ur linescores (competitor.score saknas för tennis).
- **Skuggspel har ett skäl** (`analyzed_matches.shadow_reason`): low_edge | questionable |
  totals_off | match_block. Matchspärren gör nu bästa PASS i en dimension utan anomali till ett
  skuggspel (match_block) i stället för att tappa det. Skuggbokföringen visas per skäl - varje
  spärr kan utvärderas för sig. Äldre skuggspel = "Okänt skäl" (inget i efterhand gissat).
- Telegram-länken: `?sport=<sport>&m=<match_id>#analys` markerar rätt analyskort.

## 16. ETAPP 5: RESULTATBESKED I TELEGRAM (2026-11-30)
- `src/notifications/result_notifier.py`: när rättningen flyttar ett RIKTIGT spel PENDING ->
  WON/LOST/VOID köas ett besked (app_settings `result_queue`) - exakt en gång, eftersom en rättad
  rad aldrig rättas igen. `main.mode_grade` skickar kön efter varje rättning; misslyckat utskick
  (även Telegrams `ok:false`) ligger kvar, högst 48 försök (ett dygn). Skuggspel får inget besked.
- Beskedet: utfall, spel, odds, resultat i kr, slutresultat ur ESPN (NBA "Borta x – y Hemma",
  tennis setsiffror), void-orsak, resultat hittills per sport (samma ledger som sajten), länk
  till matchvyn. `live-and-grade.yml`:s rättningssteg har nu TELEGRAM_BOT_TOKEN/CHAT_ID.

## 17. TENNISBEREDSKAP: UNDERLAG PER TUR + STADSRESERV (2026-11-30)
- Kontroll mot ALLA riktiga ESPN-matcher jan 2026: lager 2 hittade bara Australian Open -
  ESPN använder sponsornamn ("Brisbane International presented by ANZ", "ASB Classic"), Sackmann
  stadsnamn. Analyserbart: ATP 53 % -> 92 %, WTA 31 % -> 72 % efter rättningen (resten = WTA 125
  utan Sackmann-data, t.ex. Canberra/Mumbai/Manila - hoppas över, rätt enligt stealth-regeln).
- `tournament_surfaces` har nu nycklar per tur (`atp|stuttgart` gräs, `wta|stuttgart` grus - en
  gemensam nyckel lät den senast uppdaterade turen skriva över den andra). Äldre nycklar utan tur
  används bara tills nästa update-db skrivit turens egna.
- Reserv: matchens stad (ESPN `comp.venue.fullName` / `event.venue.displayName`, före första
  kommat) mot turens turneringsnamn - bara EXAKT normaliserad träff, aldrig fuzzy.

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

## 19. SENA NBA-SKADEBESKED UR @UnderdogNBA (2026-11-30)
- Live-kontroll: 97 av 98 NBA-fakta i nyhetsflödet var ESPN:s egen lista; RSS gav 1; Google
  News-bryggan (@UnderdogNBA) gav 100 inlägg men 0 fakta - klassificeraren krävde "Namn: status",
  Underdog skriver "Namn (orsak) status" (t.ex. Gordon/Murray "listed questionable Monday" medan
  Denvers rapport ännu var "Yet to submit").
- `src/agents/nba_news_injuries.py`: tolkar bara rader som börjar "Namn (orsak)", status ur första
  meningen (OUT/DOUBTFUL/QUESTIONABLE; positiva/blandade besked används ALDRIG - nyheter får bara
  SKÄRPA en status). Färskhet: veckodag = matchens ET-dag och <= 48 h; tonight/today = samma ET-dag;
  långtid <= 7 d; annars <= 18 h före start. Spelaren måste finnas i EXAKT en av matchens två
  ESPN-trupper (rapidfuzz >= 88 %). Resultatet läggs in i skadelistan före skadejusteringen -
  samma regler som ESPN-skador (kvantifiering / matchen hoppas över / osäker rotationsspelare =
  bara skuggspel och indragning av öppna förslag) + riskflagga med källa.
- Testerna stänger alltid av bryggan (`tests/conftest.py`).

## 20. PLAYER PROPS (NBA) - STATISTISK MODELL, INTE CLV-JAKT (2026-11-30)
- **Bakgrund (verifierat i `C:\Users\Admin\propsbot-main\GRANSKNING_NBA.md`)**: den gamla propsboten
  limiterades. Dess modell slog INTE marknaden (Brier 0.2416 mot 0.2385); vinsten kom från CLV
  (+2.3 pe) via prisjakt mellan 7 Kambi-bolag mot Pinnacle, skanning var 10:e min, odds <= 180 s,
  livespel. Ny regel: BettMotos "aldrig player props" gäller matchmotorn; props är ett eget
  delsystem (`src/props/`) med egna, striktare regler.
- **Data**: Kambi-props (`kambi_props.py`) - tvåsidiga huvudlinjer per spelare (pts/reb/ast/fg3m/
  pr/pa/ra[/pra]), ~7 % marginal, identiska priser hos Paf/SvS/ATG; "X+"-stegar och
  kvartsmarknader används aldrig. ESPN-gamelog (`nba_stats.py`, cache 6 h i
  `props_gamelog_cache`) - innevarande + förra säsongen. Spelare matchas mot matchens två
  ESPN-trupper (rapidfuzz >= 88 %).
- **Modell**: `nba_model.py` (minuter x takt, empirisk Bayes, skattad överdispersion, korrelerade
  kombinationer) - walk-forward-testad i `backtest.py`/`scripts/props_backtest.py`.
- **Lagkamraters frånvaro** (modell v1.1, 2026-11-30): `nba_model.teammate_adjustment` - spelarens
  minuter/takt med och utan den frånvarande (bara matcher då han tillhörde laget), krympt mot en
  populationsprior, skalad efter hur mycket av basprognosen som redan bygger på matcher utan honom.
  Walk-forward på 3 008 frånvaromatcher: -0.0081 ± 0.0015 log-loss (5.5 SE), alla marknader bättre
  (reb svagast), kalibreringen klart bättre; övriga matcher exakt oförändrade. v1.1 rättade också
  delvis poängmarknadernas för smala vänstersvans. Pipeline: justeringen används ALLTID i
  sannolikheten; riktiga spel bara när effekten är MÄTT för spelaren själv (`quantified`, >= 5
  matcher med och utan) - populationsbaserad justering = skuggspel ("teammate_out").
- **Stealth/urval** (`pipeline.py`): förslag bara 30-90 min före start, edge 3.2-10 % (> 10 % =
  anomali), högst 1 per match och 3 per dag, 0.20 Kelly med tak 1 % av bankrullen, bolag växelvis.
  Spelaren Out -> ingen analys; osäker -> skugga; ny rotationsfrånvaro i laget -> skugga.
- **Bevis före pengar**: `PROPS_LIVE_MARKETS` är TOM -> varje kandidat blir skuggspel ("unvalidated")
  och varje huvudlinje en modell-mot-marknad-rad (`line_snapshots`, sport 'props'). En marknad
  läggs till först när modell mot marknad visar signifikant bättre log-loss (> 2 SE) på >= 300 linjer.
- **Lagring/rättning**: `analyzed_matches` med sport 'props', match_id "<ESPN-match>:<ESPN-spelare>".
  `src/props/grader.py` rättar mot ESPN:s box score (spelade inte = VOID, heltalslinje exakt = VOID);
  vanliga grader.py rör inte props. Indragning, resultatbesked, morgonsammanfattning gäller props också.
  Telegram-knappen för långa props-val använder radens id ("props:#123").
- **Sajt**: sport-knappen "Props" (egen data.json), matchvyn visar spelarens statistik live mot linjen.
- **Sheets** (ny design 2026-11-30, alla ark): flik "Översikt" (nyckeltal + 5 diagram: resultatkurva,
  resultat per marknad, ROI per månad, utfall, kalibrering + senaste 10 spelen) som räknar ur
  "Bets" via fliken "Beräkningar" (synlig, krävs av diagrammen). NBA-arket har även "Props",
  "Props-översikt", "Propsberäkningar". Verifierat med 8 testrader mot facit (alla värden exakta),
  testraderna borttagna. LÄRDOM: ett diagram vars serie är helt tom när det skapas tappar serien -
  hjälpkolumnerna ger därför 0 (inte tomt) när inget är avgjort. Kopiera aldrig diagram mellan ark
  (källområdena töms) - skapa om dem. Code.gs routar sport 'props' till NBA-arkets flik "Props".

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

## 22. NHL ETAPP 1: SIDOR OCH TOTALER, SKUGGLÄGE (2026-12-01)
- **Data**: NHL:s öppna API (api-web.nhle.com, gratis, ingen nyckel) - `src/data_fetchers/nhl_api.py`.
  Play-by-play per avslutad grundseriematch -> ETT aggregat i `nhl_games` (mål/skott före 55:00, sena
  mål 55-60, tomma mål, målvaktsperioder, startmålvakter, ordinarie/slutresultat, OT/SO). Hämtas en
  gång; `--mode update-db` tar förra + innevarande säsong (högst 400 matcher/körning, nyaste först,
  ~1 s/match hos API:t); live hämtar gårdagens matcher själv. Testerna stänger av API:t (conftest).
- **Verifierat live**: ESPN:s och NHL:s slutresultat inkluderar straffläggningens avgörande mål
  (UTA-NSH 6-5 "Final/SO") = Kambis "Including Overtime and Penalty Shootout". ESPN har trolig
  startmålvakt (`competitor.probables`), kopplas till NHL-id via lagets trupp (rapidfuzz >= 88 %).
  Kambi: listView `ice_hockey/nhl/all/all`, kriterier "Moneyline/Puck Line/Total Goals - Including
  Overtime and Penalty Shootout" (skiftlägesokänsligt). Regular Time-, period- och lagtotaler läses inte.
- **Modell** (`src/models/nhl_model.py`): mål före 55:00 = oberoende Poisson ur ridge-Poisson-
  regression (skott x avslut, lagens anfall/försvar + motståndarens målvakt, tidsviktad); de sista 5
  minuterna ur en EMPIRISK tabell givet ställningen (tom bur); oavgjort -> vinnaren +1 (P(avgörs i OT)
  och hemmalagets straffandel ur datan). Exakt fördelning -> alla marknader ur samma fördelning.
- **Backtest** (`scripts/nhl_backfill.py` + `scripts/nhl_backtest.py`, 4 366 matcher 2023-26):
  parametrar VALDA på 2024-25 (modell B, halveringstid 240 d, ligans målnivå 60 d), PRÖVADE på
  2025-26 + 2026-27 (1 742 matcher): moneyline -0.0112 log-loss mot baslinjen (-3.4 SE), puckline
  -0.012/-0.010 (-4.3/-3.2 SE), totaler inte signifikant. Säsongsbunden snedvridning: hemma -1.5
  +3.7 procentenheter, totaler -2-3 pe (2025-26 hade ovanligt många oavgjorda, sena mål ökar varje
  säsong). Tidsviktad sentabell och oavgjort-faktorer hjälpte INTE på valideringen -> används inte.
  Känd startmålvakt gav liten förbättring mot blandning (-0.0112 mot -0.0108).
- **Drift**: `main.NHL_LIVE_MARKETS` är TOM -> allt blir skuggspel ("unvalidated"); okänd
  startmålvakt -> "questionable" (även för bevisade marknader). En marknad läggs till först när modell
  mot marknad (line_snapshots, sport 'nhl') visar > 2 SE på >= 300 linjer. Innan något går live
  krävs även ett NHL-ark i Sheets + Code.gs-routning (sport 'nhl' finns inte där än).
- Sajt: sportknappen "NHL" (logotyper, livescore, matchvy ur ESPN:s hockey-summary med perioder,
  skott, powerplay, utespelare inkl. PP-istid, målvakter). Morgonsammanfattning och drifthälsa
  (`nhl_no_history`-larm) inkluderar NHL.
- **Etapp 2 (planerad)**: NHL-props - skott på mål + powerplay-poäng (Kambi: tvåsidiga, ~8.5 %
  marginal, verifierat). PP-istid per spelare och match finns gratis (NHL:s stats-API
  `skater/timeonice`, ESPN:s box score PPTOI) -> vem som flyttas upp i PP1 när någon saknas mäts
  med/utan-frånvaro, som NBA-propsens lagkamratsjustering. Fotboll: bara som backteststudie först.

## 23. NHL ETAPP 2: PROPS - SKOTT PÅ MÅL OCH POWERPLAY-POÄNG, SKUGGLÄGE (2026-12-01)
- **Data**: NHL:s statistik-API (`src/data_fetchers/nhl_stats.py`): `skater/summary` + `skater/timeonice`
  per matchdag (100 rader/anrop, ~12 anrop/dag), en rad per utespelare och match i `nhl_player_games`
  (skott, poäng, PP-poäng, istid, PP-istid). En dag hämtas när den är klar (dagen efter 12:00 UTC),
  bara dagar som finns i `nhl_games`; update-db högst 60 dagar/körning, live/grade de senaste dagarna.
- **Kambi** (verifierat live): "Player's shots on goal - Including Overtime" (Över/Under, en linje
  per spelare) och "Player To score at least 1 Power Play Points -  Including Overtime" (Ja/Nej =
  över/under 0.5, dubbla mellanslag - etiketter jämförs normaliserat). ~8.5 % marginal. Lagtotaler
  utan spelarnamn läses inte. Props publiceras först nära matchstart.
- **Modell** (`src/props/nhl_model.py`): istid x skottakt (krympt mot positionens snitt) x
  motståndarens släppta skott, negativ binomial; PP-istid x PP-poäng per PP-minut, Poisson.
  Parametrar VALDA på 2024-25, PRÖVADE på 2025-27: skott -0.026 log-loss mot spelarens snitt
  (-24 SE), PP-poäng -0.017 (-14 SE), kalibrering inom 1 procentenhet. Motståndarens utvisningar/
  boxplay försämrade PP-poängen -> används inte.
- **Frånvaro/PP1-uppflyttning (användarens idé)**: andra femmans spelare får ~27 % mer PP-tid när en
  ordinarie PP-spelare saknas, men VEM som flyttas upp går inte att förutsäga ur historiken - tre
  varianter (spelarspecifik med/utan, proportionell, faktor per PP-nivå skattad på 2023-24)
  förbättrade inte prognosen. Därför: ingen justering; ny frånvaro av en ordinarie PP-spelare
  (>= 2 min PP-istid) -> lagets props bara skuggspel ("teammate_out"). Skadelista = ESPN (NHL).
- **Drift**: `nhl_pipeline.NHL_PROPS_LIVE_MARKETS` TOM -> allt skuggspel; samma stealth som NBA-props
  (30-90 min före start, edge 3.2-10 %, 1/match, GEMENSAM dagskvot 3 för NBA- och NHL-props, 1 %-tak).
  Rättning mot NHL:s officiella rader (`src/props/nhl_grader.py`), match_id "<ESPN>:<NHL-spelare>:<NHL-match>".
  Sajt: sportknappen "NHL-props" (matchvyn visar spelarens skott live ur ESPN:s box). Sheets/Code.gs
  har ingen routning för sport 'nhlprops' - krävs innan en marknad går live.
- **Buggfix (gäller NBA också)**: `espn_fetcher.fetch_upcoming_matches` läste bara dagens amerikanska
  datum efter midnatt UTC -> kvällens sena västkustmatcher (02-04 UTC, mitt i props-fönstret)
  försvann. Nu läses även föregående datum (verifierat live: Pelicans-Kings, Canadiens-Mammoth).

## 24. FOTBOLLSSTUDIEN: SLÅR MODELLEN STÄNGNINGEN? NEJ (2026-12-01) - INGET LIVEFLÖDE
- **Data**: football-data.co.uk (gratis CSV, `src/data_fetchers/football_data.py`, cache data/raw/football/):
  44 264 matcher, 16 ligor (E0-E3, SC0, D1-D2, I1-I2, SP1-SP2, F1-F2, N1, B1, P1), 2019/20-2026/27, med
  skott på mål och stängningsodds (snitt alla säsonger, Pinnacle t.o.m. hösten 2025, Ö/U 2.5, AH).
  xG finns bara innevarande säsong -> kan inte backtestas än.
- **Modell** (`src/models/football_model.py`): samma ridge-Poisson-motor som NHL; mål- och skott x avslut-
  modell, uppflyttade lag med uppmätt nivå, Dixon-Coles per liga, exakt resultatfördelning (1X2, Ö/U, AH
  inkl. kvartslinjer). Studie: `scripts/football_study.py` (--tune på 2022-23, test 2023-08 -> idag).
- **Resultat (test, 20 285 matcher, aldrig sedda vid valet)**: modellen är SÄMRE än stängningen i ALLA
  16 ligor - 1X2 -0.0205 ± 0.0022 log-loss (≈ -19 SE), Ö/U 2.5 -0.0113 ± 0.0018. Optimal blandningsvikt
  för modellen (vald på 2022-23) = 0.0: modellen tillför ingen information som stängningen saknar,
  inte heller i lägre ligor. Spelsimulering (edge 3.2-11 % mot snittpriset): ROI -5 till -9 % och
  "värde mot Pinnacles stängning" -5.5/-6.5 % - edgarna var illusioner.
- **Beslut**: ingen fotboll i drift. Kan prövas igen när xG-historik finns (football-data har xG från
  2026-27) eller med annan data - studien körs om med samma skript. Prisskillnader mellan snittpris och
  Pinnacle är prisjakt/CLV och strider mot stealth-regeln - inte en väg vi tar.

## 25. TENNISSTEG 1: DAGENS MODELL MOT PINNACLE (2026-12-01)
- **Data**: tennis-data.co.uk (`src/data_fetchers/tennis_odds.py`, sökväg `hrjk-85HytOjkhth76j_ygh4jf7/`,
  cache data/raw/tennis_odds/): ATP/WTA 2000-2026, Pinnacle-stängning (PSW/PSL) t.o.m. 2025, snitt/max alla
  år, setsiffror, underlag, nivå, runda. Kopplas till Sackmann via (efternamn, initial) för båda spelarna
  inom turneringens datum (`sackmann_keys`/`td_key`), bara entydiga träffar; avbrutna matcher räknas inte.
- **Backtest** (`src/backtest/tennis_market_backtest.py`, rapport `scripts/tennis_market_report.py`):
  walk-forward 2016-2025, statistik per turneringsstart, Elo match för match, modellen OFÖRÄNDRAD
  (trötthet ingår inte). 20 054 ATP + 17 416 WTA matcher. Resultat sparas i data/raw/tennis_bt_<tur>.json.
- **Resultat**: dagens modell är SÄMRE än Pinnacle i varje segment och varje år, båda turerna: log-loss
  ATP 0.624 mot 0.591 (-0.033 ± 0.003), WTA 0.631 mot 0.601 (-0.030 ± 0.004). Blandningsvikt (vald
  2016-19) = 0.0. Spel med 3.2-11 % "edge" mot snittpriset var värda -5.5 till -6.3 % mot Pinnacles
  stängning - illusioner. Snittavvikelse mot Pinnacle 8.5 procentenheter per match (modellen är brusig).
  Markov+Elo-blandningen är bättre än var för sig (-0.033 mot -0.046/-0.051) - delarna kompletterar varandra.
- **Driftfynd**: Sackmann-kopian (Aneeshers/tennis-sackmann-archive) slutar 2026-05-25 - serve/retur-
  statistiken i produktion är ~6 månader gammal; ESPN-resultaten uppdaterar bara Elo. Måste lösas före
  säsongsstarten (steg 2).

## 26. TENNISSTEG 2: OMBYGGD MODELL MOT PINNACLE (2026-12-01) - GAPET MER ÄN HALVERAT, INGEN FÖRDEL
- Testbädd `src/backtest/tennis_harness.py` (betyg uppdateras match för match, samma 37 470 matcher och
  odds som steg 1), körs med `scripts/tennis_step2.py --tour atp|wta`. Allt valt på 2016-19, prövat 2020-25.
- Elo med Challenger/kval (ATP) resp. kval/ITF (WTA), segermarginal (games-andel) och uppehålls-K;
  serve/retur-betyg korrigerade för motståndet (online-logistisk på servepoäng, totalt + underlag) ->
  exakt Markov; kombination med logistiska vikter skattade ur data.
- Test 2020-25, fördel mot Pinnacle (log-loss): ATP dagens -0.033 -> Elo -0.020, serve/retur -0.024,
  kombination -0.016 ± 0.003; WTA -0.033 -> Elo -0.016, serve/retur -0.024, kombination -0.013 ± 0.003.
  Blandningsvikt mot Pinnacle = 0.0 för båda: modellen tillför ingen information som stängningen saknar.
  Spelens värde mot Pinnacle fortfarande ca -6 %. Produktionsmodellen är INTE utbytt (tennis är spärrad
  till skuggläge, TENNIS_LIVE_MARKETS tom); den ombyggda varianten finns i testbädden om vi går vidare.

## 27. PLAN: KONSENSUSMOTORN (2026-12-01; fas A byggd, se 28)
- Skarpa referenser (gratis, verifierat live): Pinnacle (gästgränssnitt, kräver gästnyckel - som
  propsboten), DraftKings via ESPN:s scoreboard (NBA/NHL/fotboll, öppning + stängning), Smarkets (börs,
  öppet API), Polymarket (öppet API). Rättvist pris = viktad konsensus av deviggade källor; vikterna
  skattas ur data. Egna modeller blandas in med en vikt som skattas ur rättade linjer (start 0).
- Beslut: värde = Kambi-pris x rättvis sannolikhet - 1; källkontroll (minst två källor överens);
  CLV mot Pinnacles stängning är huvudmåttet; marknader släpps/stängs automatiskt efter rullande CLV.
- Prioritet: fotbollssidor (bevisade i propsboten) -> NBA/NHL-sidor -> tennis -> props via skarp referens.
- Begränsningshantering: INGET tak per bolag (användarens beslut 2026-12-01 - Kambis avvikande priser
  finns nästan aldrig hos andra bolag, så spelen ska tas där de finns). Användaren håller själv kontona
  vid liv genom att blanda in kombinationsspel emellanåt - inget motorn styr.

## 28. KONSENSUSMOTORN FAS A: REFERENSLAGRET, SKUGGLÄGE (2026-12-01)
- `src/data_fetchers/references.py`: Pinnacle gäst-API (bulk `/sports/{id}/matchups` +
  `/markets/straight`, period 0, alt-linjer märkta, insatstak), DraftKings via ESPN:s scoreboard
  (provider 100, öppning + stängning, NBA/NHL) och Smarkets (mittpris, spread <= 4 pe, singel; tennis
  "Match winner", fotboll 1X2 + Ö/U). Devig per källa och linje: multiplikativ tvåvägs, potens trevägs.
  Takt 0.5 s mot Smarkets + omförsök på 429 (verifierat live: täta anrop ger 429).
- **Pinnacle blockeras från Sverige** (Cloudflare 403, även pinnacle.com) - fungerar från GitHub Actions.
  Gästnyckeln är Pinnacles PUBLIKA webbnyckel men läses ENDAST ur `PINNACLE_GUEST_KEY` (.env / GitHub
  Secret) - aldrig i koden (publikt repo). Utan nyckel hoppas Pinnacle över (status "saknar nyckel").
- Koppling till våra matcher: DraftKings via ESPN-id; övriga via namn (rapidfuzz >= 88, tennis
  efternamn) + starttid (3 h, tennis 8 h) - exakt EN referensmatch per källa, annars ingen.
- `src/agents/reference_shadow.py:collect` körs i varje live-körning, OBEROENDE av modellerna och deras
  spärrar: `ref_quotes` (första + senaste före start per källa och EXAKT linje; Kambi bara huvudlinjer
  och linjer som en referens har) och `ref_candidates` (Kambi-värde mot konsensus 1-15 %, källor > 6 pe
  isär = datafel). Konsensus fas A = medel av källorna; vikter skattas i fas B.
- Utvärdering: `clv_report` - CLV mot Pinnacles stängning (huvudmått) och konsensusens, per sport,
  marknad och värdeintervall; stängning räknas bara om uppdaterad <= 90 min före start. Rad i
  morgonsammanfattningen. `--mode ref-report` + manuell workflow `ref-check.yml` (sparar inte cachen).
- Verifierat lokalt 2026-12-01: 23 matcher, 122 Kambi-linjer med referens på exakt linje, 0 källkonflikter.

## 29. KONSENSUSMOTORN FAS B: BESLUTSMOTORN (2026-12-01)
- `src/agents/consensus_engine.py` (rena funktioner) + orkestrering i `reference_shadow.py` (`collect` med
  bankrulle = riktiga beslut). Rättvis sannolikhet = viktat logit-medel av källorna på EXAKT linjen.
  Källkontroll: >= 2 källor högst 4 pe isär, eller Pinnacle ensam (alt-linjer) bara när marknadens
  huvudlinje har >= 2 eniga källor inkl. Pinnacle. En ensam DraftKings/Smarkets räcker aldrig.
- Vikter skattas ur data i varje körning: 1 / medelkvadratfel (logit) för källans tidiga pris (>= 3 h före
  start) mot Pinnacles stängning, krympt mot priorn {pinnacle 0.6, draftkings 0.2, smarkets 0.2} med 100
  linjers tyngd.
- Beslut: värde = Kambi-odds x p - 1, spel vid 2-15 % (alt-linjer bara p i [0.20, 0.80]), ett per match och
  dimension, 0.20 Kelly, max 2.5 %, max(100, round(x/50)*50), "spelbar till" = 1.02 / p. Samma
  förslagsflöde som modellerna (SUGGESTED -> Telegram "Ta spelet" -> Sheets), märkt
  `analyzed_matches.engine = 'konsensus'`; modellernas prövning rör aldrig motorns förslag. Motorn drar
  själv tillbaka sina förslag: linjen borta, källorna oense, värde < 0.5 %. Dataavbrott drar aldrig tillbaka.
- **Släpp/stäng per marknad (användarens val "snabbt bevis")**: `sport:marknad` släpps när >= 50
  skuggkandidater (värde >= 2 %, en per match och dimension) har snitt-CLV mot Pinnacles stängning
  >= 2 standardfel över 0; stängs när snittet för de senaste 100 är negativt. Läget i app_settings
  `consensus_live`, Telegram-besked vid ändring, rad i morgonsammanfattningen. Från start: allt skugga.
- Sajten märker motorns förslag ("skarp konsensus", "Värde", "Kambi (devig)").

## 30. KONSENSUSMOTORN FAS C: FOTBOLLSSIDOR (2026-12-01)
- **Matchkälla = Kambi** (`src/data_fetchers/kambi_football.py`): alla fotbollsmatcher inom 24 h utom
  e-sport (~60 av ~150 är e-sport, verifierat live). "Full Time" = 1X2 över 90 min, "Asian Handicap"
  (sidans egen linje, kvartslinjer), "Total Goals"/"Asian Total". Paf + Svenska Spel (delar oftast pris).
  Match-id `k<Kambi-id>`. Kambis priser hämtas bara för matcher med skarp referens i bulk (Pinnacle/
  DraftKings) - högst 150 per körning; Smarkets högst 60 matcher per körning (takt + 429).
- **DraftKings via ESPN `soccer/all`** (80-90 matcher/dag, större ligor). Viktigt fynd: ESPN har ett
  `current`-pris utöver `close` och de skiljer sig - `current` läses först (gäller även NBA/NHL).
- **Lagnamn**: `references.team_key` (brusord som FC/AC/CF bort, bara hela ord) + tröskel 80 (88 gäller
  spelarnamn); ungdoms-, dam- och B-lag (U21, Women, II, B ...) blandas aldrig med A-laget. Lokalt
  verifierat: Kambi mot DraftKings deviggat snitt 1.2 pe, max 4.3 pe på 238 linjer = rätt matcher.
- **Fotbollsregler (propsbotens beprövade)**: ETT spel per match (1X2, handikapp och total hänger ihop -
  även i `suggest_bet`), värde 2-10 %, odds 1.40-6.00, en Pinnacle-linje räknas bara med insatstak >= 500
  och då räcker Pinnacle ensam (mindre ligor har oftast ingen annan källa - där var Kambi oftast fel).
  Marknader `soccer:x12|spreads|totals` släpps per marknad som övriga (50 skuggbeslut, CLV >= 2 SE).
- **Rättning** (`src/soccer_grader.py`, egen rättare - `grader.py` hoppar över 'soccer'): ESPN:s
  fotbollstavla på lagnamn + avspark (UTC-dagen och dagen 5 h tidigare); 90 minuter, vid förlängning/
  straffar = summan av de två första periodernas mål ur summary (verifierat live). Kvartslinje = halv
  vinst/halv förlust (WON/LOST med halva beloppet), hel linje exakt = VOID. Ej hittad på 14 dygn = öppen.
- Sajten: sportknappen "Fotboll" (spel, bokföring, Modellen) + panelen "Konsensusmotorn" (alla sporter:
  beslut, CLV mot Pinnacle ± SE, släppt/skugga). Linjer visas med två decimaler (2.25, aldrig 2.2).
- **Körtid (lärdom, verifierat i GitHub 2026-12-01)**: första versionen gjorde live-körningen 13.5 min
  (alla körningar delar kö med "Ta spelet"). Orsak: ett bolag som inte erbjuder en fotbollsmatch svarar
  404 på Kambis huvudserver, och reservservern (kambicdn.org) är ONÅBAR från GitHub -> 3 x 30 s per
  anrop. Fotbollens matchpriser hämtas därför bara från huvudservern. Smarkets stryper GitHubs adresser
  (429): en brytare stänger av värden resten av körningen. Tidsbudget 180 s för fotbollen (närmast
  avspark först). Efter rättningen: live-steget 2.9 min, fotbollen 58 s (63 matcher), motorn loggar
  sekunder per sport och per källa.
- **Sheets (2026-12-01)**: egna ark "BettMoto – NHL" (`1E63gzQ_n-38BNajZW_sXio05cj6s-enbbVa7-rPFkRg`,
  med Props-flikarna för NHL-props) och "BettMoto – Fotboll" (`1QnTGUKtzXo5h8asrrn-17cRB2BQvclNbdHHwI6IZIJE`) -
  Drive-kopior av NBA-arket (en filkopia behåller diagrammen, till skillnad från att kopiera flikar),
  datarader tömda, rubriker bytta. Code.gs routar via tabellen `ROUTES` per sport (nba, props, tennis, nhl,
  nhlprops, soccer); en okänd sport avvisas (`unknown_sport`) i stället för att hamna i tennisarket.

## 31. FOTBOLLSUPPGRADERING STEG A + B1/B2 (2026-12-02)
- **Sajt**: konsensusmotorns skuggbeslut (`engine_shadow`) visas som tabell i Skuggspel (`site_export._engine_shadow_rows`,
  nyckel `engine_shadow` i varje sports data.json): match, spelval, odds, rättvis sannolikhet, värde, CLV efter avspark.
  Skuggbeslut lagras INTE i `analyzed_matches` (ingen rättning/bokföring) - bara CLV mot Pinnacles stängning.
- **Steg A** (`scripts/football_open_close.py`, football-data tidiga priser PSH/MaxH/AvgH + stängning, 38 377 matcher):
  (1) mjukt pris = BÄSTA pris (Max) tidigt, värde 2-10 % mot Pinnacles tidiga pris, odds 1.40-6.00: 9 500 spel, CLV mot
  Pinnacles stängning +2.51 % ± 0.17 (alla 7 säsonger positiva, topp-5-ligor +3.10, övriga +2.15, oavgjort +2.68 på 5 455 spel,
  värdeband 7-10 % +4.60); ROI ca +0.9 % (varians). Snittpriset (Avg) ger nästan inga värdespel (n=21) - mjuka bolag skiljer sig
  bara i enstaka bolag. Max är en ÖVERDRIVEN proxy för Kambi; sanningen mäts live. (2) MODELLEN: bästa vikt mot Pinnacles
  TIDIGA pris = 0.00 (validering 2022-23), ingen fördel på testet - modellen förutsäger varken utfall eller stängningens
  rörelse. Beslut: ingen modell i konsensusen; fotbollens kant är prisfördröjningen, inte modellen. xG prövas om i januari.
- **B1/B2 Prisspår** (`ref_track`, bara fotboll): Kambi-odds + Pinnacle-sannolikhet per spelbar linje, en rad bara vid ändring,
  rensas efter 21 d. `reference_shadow.track_report` (loggas i `--mode ref-report`): CLV per timmar före avspark och per
  "Pinnacle flyttat mot, Kambi kvar / följt / ifrån / stilla" - mäter fördröjningen live. Skuggläge, ingen beslutsändring än.
  Nästa (B3-B5): källtäckning (Smarkets-429, Polymarket), tätare fotbollsskanning, släpp av 1X2 när n >= 50.

## 32. KONSENSUSMOTORN PÅ PROPS: KAMBI MOT DRAFTKINGS (2026-12-05, skuggläge)
- **Referens = DraftKings via ESPN:s core-API** (`src/data_fetchers/dk_props.py`, gratis, ingen nyckel):
  `.../sports/{sport}/leagues/{liga}/events/{id}/competitions/{id}/odds/100/propBets`, 25 rader/sida (alla sidor
  hämtas parallellt). Bara tvåsidiga "Total <statistik>"-marknader (exakt 2 rader per spelare/typ, FÖRSTA raden
  = över - verifierat mot Kambi: 1.8 pe snittavvikelse, omvänt 7.1); "X+"-stegar m.fl. läses inte. NBA: pts/reb/
  ast/fg3m/pr/pa/ra/pra. NHL: bara skott på mål (DraftKings har INGEN powerplay-poängsmarknad -> NHL-PP-props
  saknar referens). Pinnacle har få props och läggs till som andra källa först när de visats ha linjerna.
- Verifierat live 2026-12-05: NBA 93 Kambi-linjer -> 61 på exakt samma linje hos DraftKings (32 annan linje,
  jämförs aldrig), NHL skott 33 av 38. ESPN:s `lastUpdated` är opålitlig (ibland senare än klockan).
- `src/agents/props_reference.py:record_game` (anropas från `main._record_dk_props` i båda props-looparna):
  ref_quotes (kambi + draftkings, sport 'props'/'nhlprops'), ref_candidates + engine_shadow (värde 2-15 %, en per
  spelare och marknad) och line_snapshots med sport '<props>_dk' (DraftKings sannolikhet mot Kambis, selection
  slutar på " [DK]"), som de vanliga props-rättarna rättar mot FAKTISKT utfall. Match-id som props-pipelinerna.
- **Grinden för props är strängare än för sidor** (`consensus_engine.gate_transition(..., outcome)`): utöver
  CLV (n >= 50, t >= 2, stängning = Pinnacle annars DraftKings) krävs `outcome_gate`: DraftKings måste
  förutsäga de rättade utfallen bättre än Kambi, >= 150 linjer och >= 2 SE (log-loss). Skäl: CLV mot en
  stängning från SAMMA källa som beslutet kan bli positiv bara av att källan är sen - utfallen kan inte det.
  Stängning av en släppt marknad styrs av CLV som övriga. Sajten: "DraftKings mot Kambi (utfallsbevis)".
- **Inga riktiga props-förslag byggda än**: en släppt props-marknad (`consensus_live`) ändrar inget förrän
  förslagsflödet för props ur DraftKings-sannolikheten byggs (analysfält, indragning, quota). Byggs när första
  marknaden släppts - bevis före pengar. Props-modellen (avsnitt 20) körs oförändrad bredvid som skugga.

## Arbetssätt
- **Opus 5.5 får användas vid behov** i detta projekt (åsidosätter den globala regeln "inga Opus-subagenter"): tunga matematiska modeller (O'Malley Markov-kedja, NBA-modellen, Kelly/devigging), komplex arkitektur eller buggar som misslyckas två gånger i Sonnet.
- Arbeta fas för fas och stanna efter varje fas för klartecken.
- Hemligheter (`.env`, API-nycklar) får aldrig committas.
