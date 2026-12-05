# NBA-modellen, skador, nyhetsbesked

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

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

