# BettMoto – Kvantitativ sportanalys- och bettingmotor (ATP/WTA Tennis + NBA)

Produktionsklar motor. Inga halvmesyrer, inga TODO-platshållare, noll gissningar.
Byggs fasvis (FAS 1–7); varje fas verifieras innan nästa påbörjas.

## Icke förhandlingsbara regler
Full text och motiveringar: [grundregler.md](docs/reference/grundregler.md) (auktoritativ - detta är bara minneskroken).
- **Noll-hallucination**: saknas statistik, odds, biometri eller skadestatus efter alla källor -> logga och avbryt (`RETURN NULL`). Gissa aldrig.
- **Risk**: 0.20 Fractional Kelly, max 2.5 % av bankrullen per spel (props 1 %), insats `max(100, round(stake / 50) * 50)`, avrundat nedåt om uppåt skulle gå över taket (2026-12-12). Devig ALLA odds före jämförelse. En källa som avviker kraftigt från de andra = datafel, inget spel.
- **Inget Anthropic API i drift**: Agent 1 och 3 är gratis, deterministisk Python. Återinför bara om användaren uttryckligen ber om det.
- **All tid i UTC** (enda undantag: STAT-API:s ET-baserade `day`-fält för NBA back-to-back).
- **Hemligheter och databas aldrig i git**: `.env`/nycklar och `data/betting_engine.db` committas aldrig (repot är publikt).
- **Skuggläge först**: nya marknader/modeller går bara live efter bevisregeln (modell mot marknad eller CLV, se respektive fil).
- **Granska före bygge** och arbeta fas för fas: nya funktioner presenteras och godkänns först.

## Läs före du rör ett område
Kod och workflows hänvisar till "CLAUDE.md avsnitt N" - numren gäller fortfarande, filen hittar du här.

| Avsnitt | Fil |
|---|---|
| §1, §2, §3, §4 | [grundregler.md](docs/reference/grundregler.md) |
| §5, §6, §11, §14 | [drift.md](docs/reference/drift.md) |
| §7, §8, §18, §21 | [odds-och-forslag.md](docs/reference/odds-och-forslag.md) |
| §9, §12, §15, §16 | [marknader.md](docs/reference/marknader.md) |
| §10, §19 | [nba.md](docs/reference/nba.md) |
| §13, §17, §25, §26 | [tennis.md](docs/reference/tennis.md) |
| §20, §23, §32 | [props.md](docs/reference/props.md) |
| §22 | [nhl.md](docs/reference/nhl.md) |
| §24, §30, §31, §33 | [fotboll.md](docs/reference/fotboll.md) |
| §27, §28, §29 | [konsensusmotor.md](docs/reference/konsensusmotor.md) |

| Du ska... | Läs |
|---|---|
| ändra risk, insats, devig, agentroller, kod-/tidsstandard | [grundregler.md](docs/reference/grundregler.md) |
| röra GitHub Actions, Sheets/Apps Script, appen, hälsolarm, schema | [drift.md](docs/reference/drift.md) |
| Kambi-bolag/devig, "Ta spelet", Telegram (polling/webhook, Apps Script-relä), indragning, bokföring/ledger | [odds-och-forslag.md](docs/reference/odds-och-forslag.md) |
| alla marknader/alt-linjer (`find_lines`), modell mot marknad, matchvy, besked | [marknader.md](docs/reference/marknader.md) |
| NBA-modell, skador, totaler (`NBA_TOTALS_LIVE`), @UnderdogNBA | [nba.md](docs/reference/nba.md) |
| tennismodell, underlag, Pinnacle-backtest | [tennis.md](docs/reference/tennis.md) |
| props (NBA, NHL, DraftKings-referens), props-grind (`outcome_gate`), insatstak 1 % | [props.md](docs/reference/props.md) |
| NHL sidor/totaler | [nhl.md](docs/reference/nhl.md) |
| fotboll (studien: modell mot stängning, prisfördröjning), reservkälla slutresultat (TheSportsDB), manuell rättning (`manual-grade`) | [fotboll.md](docs/reference/fotboll.md) |
| konsensusmotorn, referenskällor, släpp/stäng per marknad (CLV; för props även utfallsbevis, se `props.md`) | [konsensusmotor.md](docs/reference/konsensusmotor.md) |

Ny kunskap: skriv i rätt referensfil under nästa lediga avsnittsnummer (33, 34 ...), inte här. Rör det flera områden: skriv i filen för det primära området och lägg en hänvisning i den andra.

## Arbetssätt
- **Opus 5.5 får användas vid behov** i detta projekt (åsidosätter den globala regeln "inga Opus-subagenter"): tunga matematiska modeller (O'Malley Markov-kedja, NBA-modellen, Kelly/devigging), komplex arkitektur eller buggar som misslyckas två gånger i Sonnet.
- Arbeta fas för fas och stanna efter varje fas för klartecken.
- Hemligheter (`.env`, API-nycklar) får aldrig committas.
