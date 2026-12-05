# Tennis: dagsform, underlag, Pinnacle-studier

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

## 13. TENNIS: DAGSFORM I GAMES-MODELLEN (2026-11-30, validerad före säsongsstart)
- Walk-forward mot ~2 400 riktiga Sackmann-matcher (`src/backtest/tennis_lines_backtest.py`):
  den rena i.i.d.-modellen gav 45.5 % tresetare (verkligt 34 %), 10.4 games/set (9.9) och därmed
  1.8-2.7 games för hög total. Rättat med DAGSFORM: styrkeskillnaden varierar per match,
  x ~ N(0, form_sd), Gauss-Hermite 7 noder, matchvinsten kalibreras fortfarande exakt mot h2h.
- `tennis_lines.TOUR_FORM_SD = {"atp": 0.0502, "wta": 0.0423}` - skattat på äldre halvan,
  validerat på nyare: alla strikt korrekta mått bättre (se modulkommentaren). En sänkning av
  serve-sannolikheterna testades först och förkastades. main.py använder TOUR_FORM_SD[tur].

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

