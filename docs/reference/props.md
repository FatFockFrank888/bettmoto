# Player props: NBA, NHL, DraftKings-referens

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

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

