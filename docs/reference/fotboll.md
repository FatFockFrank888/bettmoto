# Fotboll: studie, sidor, uppgradering

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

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

**Omkörning 2026-12-12 efter devig-bytet** (backtestens 1X2 deviggas nu med power som live, tvåvägs multiplikativt): 1X2 modell mot marknad -0,0210 ± 0,0048 (förut -0,0205 ± 0,0044), Ö/U oförändrat -0,0113; rena modellspel 1X2 värde mot Pinnacles stängning -7,6 % (förut -6,5 %), ROI oförändrad -9,3 %. Slutsatsen står: modellen slår inte stängningen, blandningsvikt 0.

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


## 33. RESERVKÄLLA FÖR SLUTRESULTAT + MANUELL RÄTTNING (2026-12-06)
- Orsak: Tondela - Penafiel (Liga Portugal 2, 2026-12-05) låg kvar som ÖPPET - ESPN:s fotbollstavla saknar mindre ligor.
- `src/soccer_grader.py`: hittas matchen inte (eller saknar slutresultat) på ESPN slås den upp på TheSportsDB
  (`TsdbSoccer`, `searchevents.php?e=Hemma_vs_Borta`, publika testnyckeln 123, ca 30 anrop/min; nyckeln 3 är avstängd).
  Namnvarianter med och utan klubbprefix (CD de Tondela -> Tondela), samma koppling som ESPN (`match_side_map`, exakt EN
  träff, avspark inom 3 h) och bara status FT. AET/PEN/uppskjuten/saknat resultat -> ingen rättning (aldrig gissat).
  Verifierat live: Tondela - Penafiel 1-1. Gratis dagslistan (`eventsday`) ger bara 3 matcher och används inte.
- Manuell rättning: GitHub -> Actions -> "Manuell rättning" (`.github/workflows/manual-grade.yml`, `src/manual_grade.py`,
  `main.py --mode manual-grade`). Indata: matchnamn (delsträng), ev. marknad, slutresultat hemma/borta (fotboll, 90 min -> samma
  `settle()`) ELLER status WON/LOST/VOID (alla sporter). Rättar bara om exakt ETT öppet spel matchar. Samma bokföring som
  automatiken (databas, Sheets-GRADE, Telegram-besked, synk av modellens bokföring).
