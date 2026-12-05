# Marknader, modell mot marknad, matchvy, resultatbesked

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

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

## 12. MODELL MOT MARKNAD (2026-11-30)
- Varje analyserad matchs HUVUDLINJER (sida a / Över, ett utfall per linje) sparas i
  `line_snapshots` med modellens och marknadens sannolikhet - senaste värdet FÖRE start, frusna
  efter start. Grader rättar dem (`graded_snapshots`). `site_export.model_vs_market` jämför
  log-loss/Brier på samma utfall + standardfel för skillnaden ("Modellen bättre" först när
  fördelen > 2 SE). Visas under Bokföring och i den dagliga Telegram-sammanfattningen. Detta är det
  snabba beviset (hundratals linjer/vecka) för om modellen slår marknaden, inte de få lagda spelen.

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

