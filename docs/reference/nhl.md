# NHL: sidor och totaler

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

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

