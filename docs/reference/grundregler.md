# Grundregler: noll-hallucination, risk, agenter, kodstandard

BettMoto referensfil (ICM lager 3). Avsnittsnumren är desamma som i koden och workflows ("CLAUDE.md avsnitt N"). Ändra och komplettera HÄR, under rätt avsnittsnummer - routern i `CLAUDE.md` ska inte växa.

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

