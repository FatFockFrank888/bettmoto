# Konsensusmotorn: plan, referenslager, beslutsmotor

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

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

