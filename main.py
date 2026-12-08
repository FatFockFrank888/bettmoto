"""BettMoto CLI (FAS 5): --mode update-db | grade | live.

LÖST 2026-11-30 (tidigare öppen punkt 1): ESPN:s scoreboard/event-data för KOMMANDE tennismatcher
saknar helt ett "surface"-fält (verifierat - varken competition- eller event-nivå har det). Löst med
TVÅ lager, i prioritetsordning (aldrig gissat):
  1. Live Tennis API (livetennisapi.com, LIVE_TENNIS_API i .env) - GRATIS Free-nivå (100 anrop/dag,
     30/min, inget kreditkort - verifierat live 2026-11-30), ger `surface` OCH `format` (best-of)
     direkt per match, namnmatchad mot ESPN:s upptäckta matcher (src/data_fetchers/live_tennis_api.py).
     Täcker i första hand huvudtursnivå ATP/WTA (och ITF/Challenger, men de används inte här - se
     STEALTH-PROTOKOLL om likvida huvudmarknader).
  2. Om (1) saknar nyckel eller inte har just den matchen: HÄRLED turneringens underlag ur Sackmanns
     egen historiska data (src/utils/tournament_surface.py) - en turnerings underlag ändras i
     praktiken aldrig år till år. `--mode update-db` bygger och sparar det i databasen
     (tournament_surfaces); `--mode live` läser det därifrån (billigt, inget nytt nätverksanrop).
Täckningen är ändå INTE 100% - en del lägre nivås turneringar (t.ex. vissa WTA 125) saknas i båda
lagren eller har namn som skiljer sig för mycket för en säker fuzzy-matchning (tröskel 85% för lager
2). Sådana matcher hoppas över (loggat) istället för att gissas.

LÖST 2026-11-30 (tidigare öppen punkt om NBA): ESPN:s publika lagstatistik-endpoint saknar helt
pace/offensive-rating/defensive-rating (verifierat). Löst med STAT-API (stat-api.com, STAT_API_KEY
i .env) - src/data_fetchers/stat_api_nba.py, se dess moduldocstring för fullständig verifiering
(bl.a. att leverantörens EGEN prosabeskrivning av en tabell visade sig fel - verifierades live
istället för att lita på den). Liga-snitt (league_avg_pace/league_avg_ortg) beräknas ur ett RIKTIGT
stickprov nyligen spelade matcher (--mode update-db), inte en hårdkodad konstant.

KVARSTÅENDE, MEDVETEN FÖRENKLING i NBA-läget: spelartillgänglighet (CONFIRMED_OUT/DOUBTFUL) hanteras
bara KVALITATIVT via injury_classifier.py:s riskflaggor (samma som för tennis) - den KVANTITATIVA
marginal-justeringen i nba_model.py (usage_rate/on_off_net_rating_diff/avg_minutes per spelare)
kopplas INTE in än, eftersom det kräver att matcha en skadad spelares namn mot STAT-API:s egna
player_id (ÄNNU en namnmatchning, inte byggd denna omgång) - home_players/away_players skickas
därför som tomma listor till predict_nba_game. Flaggat tydligt, inte tyst hoppat över.

EGENTLIGEN INTE AKTIV just nu, hittat av kontrollpass 2026-11-30: injury_classifier.py:s
InjuryFact.entity_name är ALLTID ett SPELARnamn (ESPN:s entity_hint eller RotoWire "Namn: status"),
aldrig ett lagnamn. _relevant_injury_facts i mode_live_nba matchar mot home["name"]/away["name"]
(lagnamn, t.ex. "Los Angeles Lakers") - dessa matchar nästan aldrig ett spelarnamn, så
injury_facts-listan som skickas till evaluate_bet för NBA är i praktiken nästan alltid tom. Samma
kod fungerar korrekt för tennis (där entity_name/namnen BÅDA är spelarnamn). LÖST 2026-11-30 på annat
sätt: NBA-skador kommer ur ESPN + Basketball-Reference (kvantifierade, src/models/nba_injuries.py) och
sena besked ur @UnderdogNBA (src/agents/nba_news_injuries.py, spelaren slås upp i matchens två
ESPN-trupper). En live-kontroll visade att RSS-flödena gav 1 NBA-faktum av 98 - de används inte för NBA.

FIXAT 2026-11-30 (kontrollpass hittade en tyst bugg): STAT-API:s `day`-fält är US EASTERN TIME-
datumet, INTE UTC (verifierat live: en match med `game_time`=2026-05-12T02:30:00+00:00 UTC hade
`day`=20260511, dvs ET-datumet - en dag tidigare). `game_day` för back-to-back-jämförelsen
(_played_day_before) konverteras därför till ET via `_nba_game_day` innan jämförelse - annars hade
nästan alla kvällsmatcher (som startar efter ~19:00 ET, vilket är de allra flesta NBA-matcher)
jämförts mot fel datum och back-to-back-flaggan hade varit felaktig/tyst fel för dem.

Slumpmässig fördröjning mellan nätverksanrop (CLAUDE.md FAS 5): god praxis mot att överbelasta
ESPN:s/RotoWire:s/CBS:s gratis, publika endpoints - inte ett försök att dölja något otillåtet
(The Odds API anropas via sitt officiella, avsedda REST-API).

FAS 6 (Google Sheets-bokföring, 2026-11-30): TVÅ separata Google Sheets (en tennis, en NBA) tar
emot NEW_BET/GRADE via EN delad Apps Script-webhook (src/sheets_sync/apps_script/Code.gs), som
routar internt till rätt ark via payloadens "sport"-fält (SpreadsheetApp.openById). `GOOGLE_SHEETS_
WEBHOOK_URL` pekar alltså på samma webhook för båda sporterna och för GRADE - inte på två olika
URL:er. En delad hemlighet (`WEBHOOK_SHARED_SECRET`) skickas i JSON-kroppen (inte som header - Apps
Scripts doPost(e) exponerar inga request-headers, verifierat) och kontrolleras av Apps Script-sidan
innan något skrivs. webhook_sender.py gör 2 POST-försök (samma mönster som GET-hjälparna) innan den
ger upp. Se src/sheets_sync/apps_script/SETUP.md för deploy-steg (ett engångsmoment användaren
måste göra själv - Apps Scripts behörighetsgodkännande är inte något Claude ska klicka igenom).

ODDSKÄLLA BYTT 2026-11-30: The Odds API (src/data_fetchers/odds_fetcher.py, borttagen) ERSATT helt
av src/data_fetchers/kambi_odds.py - användarens tre bokmakare (Paf, Svenska Spel, ATG) körs ALLA
på Kambis plattform (verifierat mot oberoende branschkällor) och fanns INTE alls i The Odds API
(verifierat live: 25 bokmakare i ett riktigt NBA-svar, ingen av de tre - edgen räknades alltså mot
bolag användaren inte kan spela hos). Kambis öppna flöde kräver ingen nyckel. `find_h2h_line`
deviggar bara över de 1-3 bolag som FAKTISKT har matchen (aldrig gissat/antaget).

"TA SPELET" (2026-11-30): ett PASS-beslut skickas INTE längre direkt till Sheets. Det lagras lokalt
som status='SUGGESTED' (suggest_bet) och pushas som ett FÖRSLAG via Telegram med en "✅ Ta spelet"-
knapp (src/notifications/telegram_sender.py) och visas likadant på sajten (src/site_export.py).
Knapptrycket (sajten ELLER Telegram) routas via Apps Script (src/sheets_sync/apps_script/Code.gs)
till GitHubs repository_dispatch, som OMEDELBART kör `--mode process-taken`
(.github/workflows/bet-taken.yml) - detta bekräftar spelet lokalt (SUGGESTED -> PENDING) och
publicerar FÖRST DÅ till Sheets (confirm_and_publish), med de odds/edge/key_factors som gällde
NÄR FÖRSLAGET SKAPADES. Användaren bad uttryckligen om "nästan direkt", inte nästa schemalagda
30-minanderskörning. Sajtens "Ta spelet"-knapp skyddas av en EGEN, begränsad hemlighet
(TAKE_SECRET) - inte WEBHOOK_SHARED_SECRET - eftersom sajten är publik (GitHub Pages) och vem som
helst kan läsa dess JS-källkod; ett läckt TAKE_SECRET kan bara trigga en bekräftelse av ett spel
som redan var ett riktigt SUGGESTED-förslag (se db_manager.confirm_suggested_match), aldrig skapa
ett helt påhittat spel.

TELEGRAM-UPPFÖLJNING (samma dag): Telegrams EGEN webhook-leverans visade sig INTE fungera
pålitligt mot Apps Script (verifierat live, inte gissat - doPost(e) svarar alltid med en
302-omdirigering som Telegram inte följer). Löst med POLLING istället (`--mode poll-telegram`,
.github/workflows/poll-telegram.yml, var 5:e minut) - se src/notifications/telegram_sender.py:s
moduldocstring. Sajtens "Ta spelet"-knapp är opåverkad (webbläsarens fetch() följer
omdirigeringar) och förblir nästan direkt.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from src.agents.suggestion_review import anomaly_block
from src.agents.bet_selector import MatchContext, ProbFn, evaluate_lines, select_bets, selection_label
from src.agents.decision_engine import KeyFactor
from src.agents.injury_classifier import classify_news_items
from src.analysis.recent_form import analysis_payload, nba_recent_games, tennis_recent_games
from src.data_fetchers import espn_fetcher as ef
from src.data_fetchers import live_tennis_api as lta
from src.data_fetchers import stat_api_nba as stat_nba
from src.data_fetchers.news_aggregator import aggregate_news, fetch_google_news_x_bridge
from src.agents.nba_news_injuries import apply_news, parse_news
from src.data_fetchers import kambi_odds as kambi
from src.data_fetchers.tennis_biometrics_loader import run_update as update_tennis_db
from src.database.db_manager import DatabaseManager
from src.grader import grade_pending_bets
from src.props.grader import grade_props
from src.models.nba_model import (
    MARGIN_SD, TOTAL_SD, NbaTeamInputs, predict_nba_game, side_spread_probs, team_pace, total_probs,
)
from src.models.nba_injuries import (
    MIN_GAMES_EACH_SIDE, ROTATION_MINUTES, InjuredPlayer, SampleGame, TeamInjuryAdjustment,
    estimate_team_adjustment, split_by_availability,
)
from src.models.nba_regression import RegressionParams
from src.models.tennis_lines import TOUR_FORM_SD, build_tennis_line_model
from src.models.tennis_model import TennisPlayerInputs, predict_tennis_match
from src.sheets_sync.webhook_sender import confirm_and_publish, record_shadow, suggest_bet
from src.utils.entity_resolver import normalize_name, resolve_nba_team, resolve_tennis_player
from src.utils.tournament_surface import (resolve_by_city, resolve_tournament_surface, tour_index,
                                          update_tournament_surfaces)

log = logging.getLogger(__name__)

SurfaceResolver = Callable[[str], Optional[str]]  # (turneringsnamn) -> "hard"/"clay"/"grass" eller None


def _no_surface_source(_tournament_name: str) -> Optional[str]:
    """Fallback om ens den Sackmann-härledda databasen saknar en träff."""
    return None


def db_surface_resolver(db: DatabaseManager, tour: str = "atp", city: Optional[Callable[[str], Optional[str]]] = None
                        ) -> SurfaceResolver:
    """Bygger en SurfaceResolver (lager 2, se moduldocstring) ur den redan uppdaterade
    tournament_surfaces-tabellen - billigt, inget nätverksanrop. Läser indexet EN gång, för EN tur
    (Stuttgart har olika underlag för ATP och WTA). `city(namn)` ger matchens stad som reserv när
    turneringsnamnet inte hittas (ESPN:s sponsornamn, verifierat mot jan 2026: bara Australian Open
    träffade på namnet - Brisbane/Auckland/Adelaide/Hongkong m.fl. hade alla hoppats över)."""
    index = tour_index(db.get_tournament_surface_index(), tour)
    if not index:
        return _no_surface_source

    def resolve(tournament_name: str) -> Optional[str]:
        return resolve_tournament_surface(tournament_name, index) or (
            resolve_by_city(city(tournament_name), index) if city else None)
    return resolve


# De EXAKT fyra Grand Slam-turneringarna - stabil, verifierbar domänkunskap (inte en gissning):
# ENDA fallet där herrsingel spelas bäst av 5 set i dagens ATP/WTA-tour. WTA är ALLTID bäst av 3,
# även i dessa turneringar. Namnen matchas mot ESPN-eventets tournament-namn (t.ex. "Wimbledon",
# "US Open"), case-okänsligt, som delsträng.
GRAND_SLAM_NAMES: tuple[str, ...] = ("australian open", "roland garros", "french open", "wimbledon", "us open")


def best_of_for_match(tour: str, tournament_name: str) -> int:
    """3 för WTA alltid. För ATP: 5 om turneringen är en av de fyra Grand Slams (herrsingel spelas
    bäst av 5 där), annars 3. Det hårdkodade `best_of=3` för alla matcher var en verklig bugg
    (hittad av ett kontrollpass 2026-11-30) - fel för just Grand Slam-herrsingel."""
    if tour == "atp" and any(slam in tournament_name.lower() for slam in GRAND_SLAM_NAMES):
        return 5
    return 3


def random_delay(low: float = 2.0, high: float = 6.0) -> None:
    time.sleep(random.uniform(low, high))


def mode_update_db(db: DatabaseManager, stat_api_key: Optional[str] = None) -> None:
    for tour in ("atp", "wta"):
        n = update_tennis_db(db, tours=(tour,))
        log.info("update-db: %s klart, %d spelare uppdaterade.", tour.upper(), n)
        random_delay()
        n_surfaces = update_tournament_surfaces(db, tour)
        log.info("update-db: %s turneringsunderlag uppdaterade (%s).", n_surfaces, tour.upper())
        random_delay()
    if stat_api_key:
        try:
            saved = stat_nba.update_nba_league_averages(db, stat_api_key)
            log.info("update-db: NBA-ligasnitt %s.", "sparat" if saved else "EJ sparat (inget stickprov hittades)")
            saved = stat_nba.update_nba_regression(db, stat_api_key)
            log.info("update-db: NBA-regression mot ligasnittet %s.", "sparad" if saved else "EJ sparad")
        except Exception:
            # Tennis-delen ovan är redan sparad - ett oväntat fel i NBA-delen (t.ex. ett trasigt
            # STAT-API-svar) ska inte kasta bort det eller stoppa resten av update-db.
            log.exception("update-db: oväntat fel vid uppdatering av NBA-ligasnitt - hoppar över.")
        random_delay()
    else:
        log.warning("update-db: STAT_API_KEY saknas - NBA-ligasnitt uppdaterades inte.")
    mode_update_nhl(db)


# Första körningen hämtar en hel säsongs bakgrund (~1 s per match hos NHL:s API) - högst så här
# många matcher per körning, nyaste först, så att en update-db aldrig blockerar kön länge.
NHL_UPDATE_MAX_GAMES = 400
NHL_UPDATE_MAX_DAYS = 60       # spelarstatistik: matchdagar per körning (~12 anrop/dag)


def mode_update_nhl(db: DatabaseManager, now: Optional[datetime] = None) -> None:
    """NHL-historik (src/data_fetchers/nhl_api.py): förra säsongen + innevarande, bara nya matcher.
    Får aldrig fälla resten av update-db."""
    from src.data_fetchers import nhl_api
    now = now or datetime.now(timezone.utc)
    try:
        season = nhl_api.nhl_season_of(now.date())
        start = nhl_api.season_start(season - 10001)
        counts = nhl_api.update_nhl_games(db, start, now.date(), max_games=NHL_UPDATE_MAX_GAMES)
        log.info("update-db: NHL-matcher %s (totalt %d sparade).", counts, len(db.nhl_game_ids()))
    except Exception:
        log.exception("update-db: NHL-historiken kunde inte uppdateras - försöker igen nästa körning.")
    try:   # NHL-props: spelarrader per matchdag (~12 anrop/dag, nyaste först)
        from src.data_fetchers import nhl_stats
        log.info("update-db: NHL-spelardagar %s.", nhl_stats.update_player_days(db, now=now, max_days=NHL_UPDATE_MAX_DAYS))
    except Exception:
        log.exception("update-db: NHL-spelarstatistiken kunde inte uppdateras - försöker igen nästa körning.")


def _props_graded_hook(db: DatabaseManager, webhook_url: Optional[str], webhook_secret: Optional[str]):
    """Riktigt props-spel avgjort: Sheets (GRADE) + resultatbesked i Telegram - samma som övriga spel."""
    from src.grader import _sport_totals
    from src.notifications.result_notifier import enqueue_result
    from src.sheets_sync.webhook_sender import send_grade_update

    def hook(bet: dict, status: str, profit: float, note: str) -> None:
        if webhook_url and not send_grade_update(bet["match_id"], bet["market"], bet["selection"], status, profit,
                                                 "props", webhook_url, secret=webhook_secret):
            log.warning("GRADE-webhook (props) misslyckades för %s/%s.", bet["match_id"], bet["selection"])
        enqueue_result(db, bet, status, profit, note if status == "VOID" else None, None,
                       totals_fn=_sport_totals(db), score=f"{bet['match_name']}: {note}")
    return hook


def mode_grade(db: DatabaseManager, webhook_url: Optional[str], webhook_secret: Optional[str] = None,
               telegram_token: Optional[str] = None, telegram_chat_id: Optional[str] = None) -> None:
    counts = grade_pending_bets(db, webhook_url=webhook_url, webhook_secret=webhook_secret)
    log.info("grade: klart - %s", counts)
    # Etapp 5: resultatbesked för spel som just avgjorts (och kvarliggande från en tidigare körning
    # där Telegram inte svarade). Får aldrig fälla rättningen.
    # Player props: egen rättning mot ESPN:s box score (src/props/grader.py).
    try:
        log.info("grade (props): %s", grade_props(db, on_real_graded=_props_graded_hook(db, webhook_url, webhook_secret)))
    except Exception:
        log.exception("grade (props): oväntat fel - försöker igen nästa körning.")
    # NHL-props: rättas mot NHL:s officiella spelarstatistik (src/props/nhl_grader.py) - hämtar först
    # gårdagens matcher/spelarrader (billigt när allt redan finns).
    try:
        from src.data_fetchers import nhl_api, nhl_stats
        from src.props.nhl_grader import grade_nhl_props
        now = datetime.now(timezone.utc)
        nhl_api.update_nhl_games(db, (now - timedelta(days=4)).date(), now.date(), max_games=60)
        nhl_stats.update_player_days(db, now=now, max_days=4)
        log.info("grade (NHL-props): %s", grade_nhl_props(db, on_real_graded=_props_graded_hook(db, webhook_url, webhook_secret)))
    except Exception:
        log.exception("grade (NHL-props): oväntat fel - försöker igen nästa körning.")
    # Fotboll (konsensusmotorn fas C): egen rättning mot ESPN:s fotbollstavla, 90 minuter (src/soccer_grader.py).
    try:
        from src.soccer_grader import grade_soccer
        log.info("grade (fotboll): %s", grade_soccer(db, webhook_url=webhook_url, webhook_secret=webhook_secret))
    except Exception:
        log.exception("grade (fotboll): oväntat fel - försöker igen nästa körning.")
    # Modellens bokföring: alla rekommenderade spel (tagna eller inte) till Sheets-fliken "Rekommenderade".
    try:
        from src.sheets_sync.suggestion_sync import sync_suggestions
        log.info("grade: rekommenderade -> Sheets - %s", sync_suggestions(db, webhook_url, webhook_secret))
    except Exception:
        log.exception("grade: synk av rekommenderade spel misslyckades - försöker igen nästa körning.")
    from src.notifications.result_notifier import flush_results
    try:
        log.info("grade: resultatbesked - %s", flush_results(db, telegram_token, telegram_chat_id))
    except Exception:
        log.exception("grade: resultatbesked kunde inte skickas - försöker igen nästa körning.")


def mode_manual_grade(db: DatabaseManager, webhook_url: Optional[str], webhook_secret: Optional[str],
                      telegram_token: Optional[str], telegram_chat_id: Optional[str]) -> None:
    """Manuell rättning av ETT spel (src/manual_grade.py) - indata som MANUAL_*-miljövariabler från
    arbetsflödet manual-grade.yml. Misslyckas (exit 1) om spelet inte pekas ut entydigt."""
    from src.manual_grade import manual_grade
    from src.notifications.result_notifier import flush_results
    from src.sheets_sync.suggestion_sync import sync_suggestions

    def num(name: str) -> Optional[int]:
        v = (os.environ.get(name) or "").strip()
        return int(v) if v else None
    res = manual_grade(db, os.environ.get("MANUAL_MATCH") or "", os.environ.get("MANUAL_MARKET") or None,
                       num("MANUAL_HOME"), num("MANUAL_AWAY"), os.environ.get("MANUAL_STATUS") or None,
                       webhook_url=webhook_url, webhook_secret=webhook_secret)
    log.info("manual-grade: %s", res["msg"])
    if not res["ok"]:
        raise SystemExit(f"manual-grade: {res['msg']}")
    for fn in (lambda: sync_suggestions(db, webhook_url, webhook_secret), lambda: flush_results(db, telegram_token, telegram_chat_id)):
        try:
            log.info("manual-grade: %s", fn())
        except Exception:
            log.exception("manual-grade: efterarbete misslyckades - tas av nästa ordinarie körning.")


def mode_build_site(
    db: DatabaseManager, webhook_url: Optional[str] = None, take_secret: Optional[str] = None,
    out_dir: str = "site",
) -> None:
    """Bygger den statiska sajten (FAS: interface/overlay) - se src/site_export.py. Körs efter
    varje live-and-grade-körning, publiceras av .github/workflows/pages.yml."""
    from pathlib import Path

    from src.site_export import build_site
    build_site(db, Path(out_dir), webhook_url=webhook_url, take_secret=take_secret)
    log.info("build-site: klart (%s).", out_dir)


def mode_poll_telegram(
    db: DatabaseManager, telegram_token: str, telegram_chat_id: str,
    webhook_url: Optional[str], webhook_secret: Optional[str] = None,
) -> dict[str, int]:
    """FAS: 'Ta spelet' via Telegram - POLLING var 5:e minut (.github/workflows/poll-telegram.yml),
    INTE webhook (se src/notifications/telegram_sender.py:s moduldocstring för varför - Apps
    Scripts 302-svar gör Telegrams egen webhook-leverans opålitlig, verifierat live)."""
    from src.notifications.telegram_sender import answer_callback_query, poll_callback_queries, send_confirmation

    counts = {"checked": 0, "confirmed": 0, "not_found": 0}
    last_update_id = db.get_setting("telegram_last_update_id")
    offset = int(last_update_id) if last_update_id is not None else None
    take_requests, new_offset = poll_callback_queries(telegram_token, telegram_chat_id, offset=offset)
    counts["checked"] = len(take_requests)
    for req in take_requests:
        if not webhook_url:
            log.warning("poll-telegram: GOOGLE_SHEETS_WEBHOOK_URL saknas - kan inte publicera %s/%s/%s.",
                       req.match_id, req.market, req.selection)
            continue
        if req.match_id.startswith("#"):
            # Kort knappdata (player props, "props:#123"): slå upp raden - samma sport krävs, annars
            # vore det ett knapptryck som pekar fel (förfalskat eller gammalt) och ignoreras.
            row = db.get_match_by_id(int(req.match_id[1:]))
            if row is None or row.get("sport") != req.sport:
                log.warning("poll-telegram: okänd rad %s för %s - ignoreras.", req.match_id, req.sport)
                continue
            req = req.__class__(**{**req.__dict__, "match_id": row["match_id"], "market": row["market"],
                                   "selection": row["selection"]})
        status = confirm_and_publish(req.match_id, req.market, req.selection, req.sport, db,
                                     webhook_url, secret=webhook_secret)
        log.info("poll-telegram: %s/%s/%s -> %s", req.match_id, req.market, req.selection, status)
        if status == "PUBLISHED":
            counts["confirmed"] += 1
            row = db.get_match(req.match_id, req.market, req.selection)
            answer_callback_query(telegram_token, req.callback_query_id, "Taget - bokfört!")
            if row is not None:
                send_confirmation(telegram_token, telegram_chat_id, row["match_name"], row["selection"], row["stake_sek"])
        else:
            counts["not_found"] += 1
            answer_callback_query(telegram_token, req.callback_query_id,
                                  "Matchen har redan startat - förslaget gäller inte längre." if status == "EXPIRED"
                                  else "Förslaget är indraget - analysen står inte längre för det." if status == "WITHDRAWN"
                                  else "Hittades inte (redan taget?).")
    if new_offset is not None:
        db.set_setting("telegram_last_update_id", str(new_offset))
    return counts


def mode_process_taken(
    db: DatabaseManager, sport: str, match_id: str, market: str, selection: str,
    webhook_url: Optional[str], webhook_secret: Optional[str] = None,
    telegram_token: Optional[str] = None, telegram_chat_id: Optional[str] = None,
) -> str:
    """"Ta spelet" bekräftad (FAS: interface/overlay). Triggas av .github/workflows/bet-taken.yml
    (repository_dispatch, `client_payload` ger sport/match_id/market/selection) - körs OMEDELBART,
    inte på nästa schemalagda 30-minuterskörning (användaren bad uttryckligen om det).

    Returnerar webhook_sender.confirm_and_publish:s status. 'NOT_FOUND' är INTE ett fel - det
    betyder bara att ingen SUGGESTED-rad matchade (t.ex. redan bekräftad, eller ett förfalskat
    anrop mot ett påhittat match_id/market/selection) - inget spel skapas då, se db_manager.
    confirm_suggested_match. Kräver webhook_url (annars publiceras spelet aldrig till Sheets)."""
    if not webhook_url:
        log.warning("process-taken: GOOGLE_SHEETS_WEBHOOK_URL saknas - kan inte publicera %s/%s/%s.",
                   match_id, market, selection)
        return "POST_FAILED"
    status = confirm_and_publish(match_id, market, selection, sport, db, webhook_url, secret=webhook_secret)
    log.info("process-taken: %s/%s/%s -> %s", match_id, market, selection, status)
    if status == "WITHDRAWN" and telegram_token and telegram_chat_id:
        from src.notifications.telegram_sender import send_text
        send_text(telegram_token, telegram_chat_id,
                  f"Inte bokfört: förslaget {selection} var redan indraget - analysen står inte längre för det.")
    if status == "PUBLISHED" and telegram_token and telegram_chat_id:
        row = db.get_match(match_id, market, selection)
        if row is not None:
            from src.notifications.telegram_sender import send_confirmation
            send_confirmation(telegram_token, telegram_chat_id, row["match_name"], row["selection"], row["stake_sek"])
    return status


def _player_inputs_from_db_row(row: dict) -> TennisPlayerInputs:
    return TennisPlayerInputs(
        spw_pct=row.get("spw_pct"), rpw_pct=row.get("rpw_pct"), overall_win_pct=row.get("overall_win_pct"),
        win_vs_lefty_pct=row.get("win_vs_lefty_pct"), win_vs_tall_pct=row.get("win_vs_tall_pct"),
        win_vs_short_pct=row.get("win_vs_short_pct"), hand=row.get("hand", "U"), height_cm=row.get("height_cm"),
        elo_hard=row.get("elo_hard"), elo_clay=row.get("elo_clay"), elo_grass=row.get("elo_grass"),
        minutes_played_7d=row.get("minutes_played_7d"),
        last_match_date=datetime.fromisoformat(row["last_match_date"]) if row.get("last_match_date") else None,
        last_match_sets_played=row.get("last_match_sets_played"), last_match_total_games=row.get("last_match_total_games"),
    )


def _relevant_injury_facts(facts: list, *names: str) -> list:
    targets = {normalize_name(n) for n in names}
    return [f for f in facts if normalize_name(f.entity_name) in targets]


def _snapshot_main_lines(db: DatabaseManager, decisions: list, side_a_name: str,
                         now: Optional[datetime] = None) -> None:
    """Modell mot marknad: ETT utfall per huvudlinje sparas för utvärdering (db_manager.line_snapshots):
    sida a (hemmalaget/spelare A) för h2h och handikapp, Över för totalen - motsatt sida är samma
    information speglad och skulle bara dubbelräknas."""
    rows = [{"match_id": d.match_id, "sport": d.sport, "market": d.market, "selection": d.selection, "pick": d.pick,
             "line": d.line, "model_prob": d.model_prob, "no_vig_prob": d.no_vig_prob, "odds": d.odds,
             "start_time": d.start_time}
            for d in decisions if d.is_main_line and d.pick in (side_a_name, "Over")]
    try:
        db.upsert_line_snapshots(rows, now=now) if now is not None else db.upsert_line_snapshots(rows)
    except Exception:
        log.exception("Kunde inte spara huvudlinjer för utvärdering - påverkar inte spelen.")


def _offered(lines: list, names: dict[str, str]) -> set[tuple[str, str]]:
    """{(market, selection)} som bolagen erbjuder i den här körningen - samma etiketter som besluten."""
    return {(ln.market, selection_label(ln, names)[0]) for ln in lines}


def _review_open_suggestions(db: DatabaseManager, match_id: str, decisions: list, blocked: Optional[str],
                             telegram_token: Optional[str], telegram_chat_id: Optional[str], counts: dict,
                             offered: Optional[set[tuple[str, str]]] = None) -> None:
    """Drar tillbaka matchens öppna förslag som den nya analysen inte längre står för (se
    src/agents/suggestion_review.py). Får aldrig stoppa analysen."""
    from src.agents.suggestion_review import withdraw_reason
    from src.notifications.telegram_sender import format_withdrawal_text, send_text
    try:
        for row in db.get_bets_for_match(match_id):
            if row["status"] != "SUGGESTED" or row.get("is_shadow") or row.get("engine") == "konsensus":
                continue   # konsensusmotorns förslag prövas av motorn själv (reference_shadow._review_open)
            reason = withdraw_reason(row, decisions, blocked, offered)
            if reason is None or not db.withdraw_suggestion(match_id, row["market"], row["selection"], reason):
                continue
            counts["withdrawn"] = counts.get("withdrawn", 0) + 1
            log.warning("Förslag indraget: %s %s/%s - %s", match_id, row["market"], row["selection"], reason)
            if telegram_token and telegram_chat_id:
                try:   # ett Telegram-fel får inte stoppa prövningen av matchens övriga förslag
                    send_text(telegram_token, telegram_chat_id, format_withdrawal_text(row, reason), silent=True)
                except Exception:
                    log.exception("Telegram-besked om indraget förslag kunde inte skickas (%s).", match_id)
    except Exception:
        log.exception("Kunde inte pröva öppna förslag för %s - fortsätter.", match_id)


def _record_selection(sel, db, telegram_token, telegram_chat_id, counts: dict[str, int], label: str) -> None:
    """Persisterar bet_selector:s val: PASS -> förslag (Telegram + sajt), bästa nära-miss -> skuggspel."""
    for note in sel.notes:
        log.info("%s: %s", label, note)
    for decision in sel.picks:
        status = suggest_bet(decision, db, telegram_token=telegram_token, telegram_chat_id=telegram_chat_id)
        if status == "SUGGESTED":
            counts["suggested"] += 1
    for decision in sel.shadows:
        if record_shadow(decision, db) == "SHADOW":
            counts["shadow"] += 1


def _tennis_prob_fn(result, line_model) -> ProbFn:
    """Modellens (P(vinst), P(push)) per Kambi-utfall. h2h = modellens slutliga, blandade
    sannolikhet (Markov+Elo+trötthet); handikapp/totals ur den KALIBRERADE games-fördelningen
    (tennis_lines.py - matchvinsten där är exakt samma tal, så marknaderna motsäger inte varandra)."""
    def prob(ln: kambi.MarketLine):
        if ln.market == "h2h":
            p_a = result.model_prob_a
            return (p_a if ln.side == "a" else 1.0 - p_a), 0.0
        if ln.market == "spreads":
            return line_model.handicap_probs(ln.side, ln.line)
        return line_model.total_probs(ln.side, ln.line)
    return prob


def _tennis_analysis_fn(names: dict[str, str], games: dict[str, list], iocs: dict[str, Optional[str]],
                        line_model, tournament: str, surface: str, best_of: int):
    def build(ln: kambi.MarketLine) -> dict:
        pick = "a" if ln.market == "totals" else ln.side
        opp = "b" if pick == "a" else "a"
        if ln.market == "totals":
            expected = {"Förväntade games (modell)": round(line_model.expected_total_games, 2)}
        else:
            margin = line_model.expected_game_margin_a * (1 if pick == "a" else -1)
            expected = {f"Förväntad games-marginal {names[pick]} (modell)": round(margin, 2)}
        payload = analysis_payload(ln.market, ln.side, ln.line, names[pick], names[opp],
                                   games[pick], games[opp], expected, unit="games")
        payload["participants"] = [{"name": names[s], "ioc": iocs.get(s)} for s in ("a", "b")]
        payload["context"] = {"tournament": tournament, "surface": surface, "best_of": best_of}
        return payload
    return build


# Live Tennis API:s gratisnivå: 100 anrop/dygn (verifierat). Botten kan startas både av GitHubs eget
# schema och av Apps Scripts tick30 - en egen räknare i databasen garanterar att gränsen aldrig nås,
# oavsett hur många körningar som startas (lager 2, Sackmann-underlaget, tar över när budgeten är slut).
LIVE_TENNIS_DAILY_BUDGET: int = 90


def _live_tennis_budget_ok(db: DatabaseManager, now: datetime) -> bool:
    used = db.get_setting(f"lta_calls_{now.strftime('%Y%m%d')}")
    return int(used or 0) < LIVE_TENNIS_DAILY_BUDGET


def _count_live_tennis_call(db: DatabaseManager, now: datetime) -> None:
    key = f"lta_calls_{now.strftime('%Y%m%d')}"
    db.set_setting(key, str(int(db.get_setting(key) or 0) + 1))


# TENNIS (2026-12-01, tennissteg 1): dagens modell är SÄMRE än Pinnacles stängning i alla segment och år
# (2016-2025, 37 470 matcher, -0.03 log-loss; spelens värde mot Pinnacle -6 %, CLAUDE.md avsnitt 25) ->
# allt tennis blir skuggspel ("unvalidated") tills en marknad bevisats (modell mot marknad, > 2 SE på
# >= 300 linjer, eller en ombyggd modell som slår stängningen i backtestet). Tom = allt skugga.
TENNIS_LIVE_MARKETS: set[str] = set()


def mode_live_tennis(
    db: DatabaseManager, bankroll_sek: float, telegram_token: Optional[str] = None,
    telegram_chat_id: Optional[str] = None,
    surface_resolver: Optional[SurfaceResolver] = None, live_tennis_api_key: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    """Live-analys för tennis. Returnerar räknare (analyzed/skipped_*) för rapportering/tester.

    Underlag/best-of avgörs i prioritetsordning per match (se moduldocstring, aldrig gissat):
    1. Live Tennis API (om live_tennis_api_key angiven), namnmatchad.
    2. `surface_resolver`/`best_of_for_match` (default: den Sackmann-härledda databasen via
       db_surface_resolver, respektive Grand Slam-listan) om (1) saknas eller inte har matchen.

    ETAPP 3: ALLA marknader och linjer hos Kambi (Paf/Svenska Spel/ATG) - h2h för båda spelarna,
    varje game handicap-linje och varje total games-linje - bedöms; bet_selector väljer högst ett
    sid-spel och ett total-spel per match (se dess moduldocstring). PASS -> förslag ("Ta spelet"),
    bästa nära-miss -> skuggspel. match_name är nu "Spelare A – Spelare B" (ESPN:s event-namn för
    tennis är TURNERINGENS namn - det sparas istället i analysens context).
    """
    now = now or datetime.now(timezone.utc)
    counts = {"analyzed": 0, "skipped_unresolved_player": 0, "skipped_unknown_surface": 0,
             "skipped_no_odds": 0, "suggested": 0, "shadow": 0, "lines_evaluated": 0}
    injury_facts = classify_news_items(aggregate_news())

    injected_resolver = surface_resolver
    for tour in ("atp", "wta"):
        name_index = db.get_name_index(tour.upper())
        players_by_id = {p["player_id"]: p for p in db.get_tennis_players(tour.upper())}
        city_of: dict[str, Optional[str]] = {}
        surface_resolver = injected_resolver or db_surface_resolver(db, tour, city=city_of.get)
        try:
            upcoming = ef.fetch_upcoming_matches(tour, now, window_hours=36)
        except Exception:
            log.exception("Oväntat fel vid hämtning av kommande %s-matcher - hoppar över turen.", tour.upper())
            continue
        random_delay()

        try:
            kambi_matches = kambi.fetch_matches(tour)
        except Exception:
            log.exception("Oväntat fel vid hämtning av Kambi-odds för %s - fortsätter utan odds för turen.", tour.upper())
            kambi_matches = {}

        live_tennis_matches: list = []
        if live_tennis_api_key and not _live_tennis_budget_ok(db, now):
            log.warning("Live Tennis API: dagsbudgeten (%d anrop) är förbrukad - använder det Sackmann-härledda "
                        "underlaget (lager 2) resten av dygnet.", LIVE_TENNIS_DAILY_BUDGET)
        elif live_tennis_api_key:
            _count_live_tennis_call(db, now)
            try:
                live_tennis_matches = lta.fetch_matches(tour, live_tennis_api_key, status="upcoming")
            except Exception:
                log.exception("Oväntat fel vid hämtning av Live Tennis API för %s - fortsätter utan.", tour.upper())
                live_tennis_matches = []
            random_delay()

        for match in upcoming:
            try:
                if len(match.competitors) != 2:
                    continue
                resolved = [resolve_tennis_player(c["name"], name_index) for c in match.competitors]
                if any(r is None for r in resolved):
                    counts["skipped_unresolved_player"] += 1
                    continue
                (pid_a, _), (pid_b, _) = resolved
                row_a, row_b = players_by_id[pid_a], players_by_id[pid_b]
                name_a, name_b = row_a["full_name"], row_b["full_name"]

                lt_match = (lta.find_match_by_names(live_tennis_matches, name_a, name_b, near_time=match.start_time)
                           if live_tennis_matches else None)
                city_of[match.name] = match.venue_city
                surface = (lt_match.surface if lt_match else None) or surface_resolver(match.name)
                if surface not in ("hard", "clay", "grass"):
                    counts["skipped_unknown_surface"] += 1
                    continue
                best_of = (lt_match.best_of if lt_match else None) or best_of_for_match(tour, match.name)

                player_a = _player_inputs_from_db_row(row_a)
                player_b = _player_inputs_from_db_row(row_b)
                result = predict_tennis_match(player_a, player_b, tour.upper(), surface, best_of, match.start_time)
                if result.status != "OK":
                    counts["skipped_unresolved_player"] += 1
                    continue

                lines = kambi.find_lines(kambi_matches, name_a, name_b, tour, near_time=match.start_time)
                if not lines:
                    counts["skipped_no_odds"] += 1
                    if kambi_matches:   # hämtningen fungerade - matchen är borttagen hos bolagen
                        _review_open_suggestions(db, match.event_id, [], "matchen finns inte längre hos bolagen",
                                                 telegram_token, telegram_chat_id, counts)
                    continue

                # Dagsform (uppmätt per tur, se tennis_lines.TOUR_FORM_SD) - utan den överskattade
                # modellen totalen med ~2 games i walk-forward-testet mot riktiga matcher.
                line_model = build_tennis_line_model(result.p_serve_a, result.p_serve_b, best_of, result.model_prob_a,
                                                     form_sd=TOUR_FORM_SD[tour])
                names = {"a": name_a, "b": name_b}
                games = {"a": tennis_recent_games(json.loads(row_a.get("recent_matches_json") or "[]"), best_of),
                         "b": tennis_recent_games(json.loads(row_b.get("recent_matches_json") or "[]"), best_of)}
                elo_field = f"elo_{surface}"
                elo_diff = KeyFactor("Elo-skillnad (underlag)",
                                     (getattr(player_a, elo_field) or 0) - (getattr(player_b, elo_field) or 0))
                serve = KeyFactor("Serve-edge A (poäng)", (result.p_serve_a - result.p_serve_b) * 100, " %")
                ctx = MatchContext(
                    match_id=match.event_id, sport="tennis", match_name=f"{name_a} – {name_b}",
                    names=names, start_time=match.start_time.isoformat(), bankroll_sek=bankroll_sek,
                    key_diagnostics={
                        "h2h": {"elo": elo_diff, "serve": serve},
                        "spreads": {"margin": KeyFactor("Förväntad games-marginal A",
                                                        line_model.expected_game_margin_a, " games"),
                                    "elo": elo_diff, "serve": serve},
                        "totals": {"total": KeyFactor("Förväntade games", line_model.expected_total_games, " games"),
                                   "serve_sum": KeyFactor("Serve-styrka (summa)",
                                                          (result.p_serve_a + result.p_serve_b) * 100, " %")},
                    },
                    injury_facts=_relevant_injury_facts(injury_facts, name_a, name_b),
                    analysis_for=_tennis_analysis_fn(names, games, {"a": row_a.get("ioc"), "b": row_b.get("ioc")},
                                                     line_model, match.name, surface, best_of),
                )
                decisions = evaluate_lines(lines, _tennis_prob_fn(result, line_model), ctx)
                _snapshot_main_lines(db, decisions, name_a)
                counts["analyzed"] += 1
                counts["lines_evaluated"] += len(decisions)
                _review_open_suggestions(db, match.event_id, decisions, anomaly_block(decisions),
                                         telegram_token, telegram_chat_id, counts, offered=_offered(lines, names))
                selection = select_bets(decisions)
                gated = [d for d in selection.picks if d.market not in TENNIS_LIVE_MARKETS]
                if gated:
                    selection.shadows += [d.model_copy(update={"stealth_status": "REJECT_LOW_EDGE",
                                                               "shadow_reason": "unvalidated"}) for d in gated]
                    selection.picks = [d for d in selection.picks if d not in gated]
                    selection.notes.append("Tennis endast skuggspel tills modellen slår marknaden (TENNIS_LIVE_MARKETS).")
                _record_selection(selection, db, telegram_token, telegram_chat_id, counts, f"tennis {match.event_id}")
            except Exception:
                # En enskild matchs oväntade fel (t.ex. ett ofullständigt API-svar) ska aldrig
                # stoppa resten av körningen - logga och fortsätt med nästa match.
                log.exception("Oväntat fel vid analys av match %s (%s) - hoppar över.",
                             match.event_id, match.name)
                counts["errors"] = counts.get("errors", 0) + 1
    return counts


_NBA_DAY_ZONE = ZoneInfo("America/New_York")

# NBA-TOTALER ENDAST SOM SKUGGSPEL (beslut 2026-11-30, ur walk-forward-backtestet - inte antaget):
# modellens total förutsäger knappt bättre än en naiv gissning (RMSE 19.17 mot 19.25 för snittet av
# lagens egna matchtotaler, 232 matcher), medan sidan har mätbar förmåga (marginal 14.49 mot 15.54).
# En modell utan bevisad förmåga att förutsäga totalen kan inte slå marknadens totallinje - skillnader
# mot linjen är då mest brus. Totalerna spåras därför som SKUGGSPEL (graderas, syns i Skuggspel-fliken)
# tills skuggbokföringen visar positivt resultat; sätt då True. Sidor (h2h/spreads) påverkas inte.
NBA_TOTALS_LIVE: bool = False


def _nba_game_day(start_time: datetime) -> int:
    """STAT-API:s `day`-fält är US EASTERN TIME-datumet, inte UTC (verifierat live 2026-11-30 - se
    main.py:s moduldocstring). `start_time` är tz-medveten UTC (från espn_fetcher) - konverteras
    till ET innan den jämförs mot `GameRef.day`, annars jämförs fel datum för nästan alla
    kvällsmatcher."""
    return int(start_time.astimezone(_NBA_DAY_ZONE).strftime("%Y%m%d"))


def _played_day_before(games: list, game_day: int) -> bool:
    """True om laget spelade en avslutad ("Final") match dagen FÖRE game_day (ET-datum, se
    _nba_game_day) - back-to-back."""
    from datetime import timedelta

    try:
        d = datetime.strptime(str(game_day), "%Y%m%d")
    except ValueError:
        return False
    prev_day = int((d - timedelta(days=1)).strftime("%Y%m%d"))
    return any(g.day == prev_day and g.status == "Final" for g in games)


def _nba_prob_fn(result) -> ProbFn:
    """(P(vinst), P(push)) per Kambi-utfall ur nba_model: h2h = N(marginal, 11.5) > 0; spreads =
    side_spread_probs ur lagets eget perspektiv (bortalaget: -marginal); totals = total_probs."""
    def prob(ln: kambi.MarketLine):
        side_margin = result.margin if ln.side == "a" else -result.margin
        if ln.market == "h2h":
            p_home = result.h2h_win_prob_home
            return (p_home if ln.side == "a" else 1.0 - p_home), 0.0
        if ln.market == "spreads":
            return side_spread_probs(side_margin, ln.line, result.margin_sd)
        return total_probs(result.exp_total_points, ln.line, ln.side, result.total_sd)
    return prob


def _nba_analysis_fn(names: dict[str, str], games: dict[str, list], logos: dict[str, Optional[str]], result):
    def build(ln: kambi.MarketLine) -> dict:
        pick = "a" if ln.market == "totals" else ln.side
        opp = "b" if pick == "a" else "a"
        if ln.market == "totals":
            expected = {"Förväntade poäng (modell)": round(result.exp_total_points, 1)}
        else:
            margin = result.margin if pick == "a" else -result.margin
            expected = {f"Förväntad marginal {names[pick]} (modell)": round(margin, 1)}
        payload = analysis_payload(ln.market, ln.side, ln.line, names[pick], names[opp],
                                   games[pick], games[opp], expected, unit="poäng")
        payload["participants"] = [{"name": names[s], "logo": logos.get(s)} for s in ("a", "b")]
        return payload
    return build


def merge_injury_sources(espn_reports: list, bbref_reports: list) -> tuple[dict, dict]:
    """(injuries_by_team, bbref_only). ESPN är primär (har id + återkomstdatum). Basketball-Reference:
      * finns ESPN-listan: spelare som BARA BBRef har blir riskflaggor i bbref_only[lag] (ingen
        kvantifiering - utan återkomstdatum vet vi inte om ett "Out" för en tidigare match gäller nu);
      * saknas ESPN-listan helt: BBRef ersätter den (espn_id slås upp i truppen senare)."""
    by_team: dict[str, list[InjuredPlayer]] = {}
    for r in espn_reports:
        abbr = resolve_nba_team(r.team_name)
        if abbr and r.player_id:
            by_team.setdefault(abbr, []).append(
                InjuredPlayer(name=r.player_name, espn_id=r.player_id, status=r.status, return_date=r.return_date))
    bbref_only: dict[str, list[str]] = {}
    known = {(abbr, normalize_name(p.name)) for abbr, ps in by_team.items() for p in ps}
    for r in bbref_reports:
        abbr = resolve_nba_team(r.team_name)
        if not abbr or (abbr, normalize_name(r.player_name)) in known:
            continue
        if espn_reports:
            bbref_only.setdefault(abbr, []).append(f"{r.player_name} ({r.status} enligt Basketball-Reference, "
                                                   "saknas i ESPN:s lista)")
        else:
            by_team.setdefault(abbr, []).append(
                InjuredPlayer(name=r.player_name, espn_id="", status=r.status, return_date=None))
    return by_team, bbref_only


def _nba_team_injury_adjustment(
    team_abbr: str, team_espn_id: Optional[str], team_id: int, games: list, season_id: int, stat_api_key: str,
    stats_cache: dict, injuries_by_team: dict, player_games_cache: dict, start_time: datetime,
    prior_var: Optional[dict] = None,
) -> TeamInjuryAdjustment:
    """Skadejustering för ETT lag (se src/models/nba_injuries.py). Urvalet är EXAKT samma
    senaste-30-matcher som build_team_inputs räknade ORtg/DRtg på (ur samma stats_cache - inga
    extra STAT-API-anrop). ESPN-gamelogen hämtas bara för lagets FRÅNVARANDE spelare, en gång per
    spelare och körning."""
    match_day = start_time.astimezone(_NBA_DAY_ZONE).date()
    players = injuries_by_team.get(team_abbr, [])
    if any(not p.espn_id for p in players) and team_espn_id:
        # Poster från Basketball-Reference saknar ESPN-id - slå upp dem i lagets ESPN-trupp (namn).
        if ("roster", team_espn_id) not in player_games_cache:
            player_games_cache[("roster", team_espn_id)] = ef.fetch_nba_roster(str(team_espn_id))
        ids = {normalize_name(r.full_name): r.player_id for r in player_games_cache[("roster", team_espn_id)]}
        players = [p if p.espn_id else InjuredPlayer(name=p.name, espn_id=ids.get(normalize_name(p.name), ""),
                                                     status=p.status, return_date=p.return_date) for p in players]
    absent, questionable = split_by_availability(players, match_day)
    day_of = {g.game_id: g.day for g in games}
    rows = stat_nba.fetch_team_recent_advanced_stats(team_id, season_id, stat_api_key, games=games,
                                                     stats_cache=stats_cache)
    sample = [SampleGame(day=day_of[r.game_id], ortg=r.offensive_rating, drtg=r.defensive_rating)
              for r in rows
              if r.game_id in day_of and r.offensive_rating is not None and r.defensive_rating is not None]
    played_days: dict[str, set[int]] = {}
    avg_minutes: dict[str, float] = {}
    fetch_failed: list[str] = []
    for p in absent:
        if p.espn_id and p.espn_id not in player_games_cache:
            player_games_cache[p.espn_id] = ef.fetch_nba_player_season_games(p.espn_id)
        if not p.espn_id:
            fetch_failed.append(p.name)
            continue
        season_games = player_games_cache.get(p.espn_id)
        if season_games is None or not team_espn_id:
            fetch_failed.append(p.name)
            continue
        mine = [g for g in season_games if g.team_espn_id == str(team_espn_id)]
        if mine:
            played_days[p.espn_id] = {_nba_game_day(g.date) for g in mine}
            avg_minutes[p.espn_id] = sum(g.minutes for g in mine) / len(mine)
    adj = estimate_team_adjustment(sample, [p for p in absent if p.name not in fetch_failed],
                                   played_days, avg_minutes, prior_var=prior_var)
    # Ingen gamelog = vi vet inte om han är en rotationsspelare -> kan inte kvantifieras (gissas aldrig).
    adj.unquantified.extend(f"{n} (ESPN-gamelog kunde inte hämtas)" for n in fetch_failed)
    for q in questionable:
        back = f", väntas tillbaka {q.return_date[:10]}" if q.return_date else ""
        label = f"{q.name} ({q.status}{back})"
        adj.questionable.append(label)
        if q.espn_id and team_espn_id:
            if q.espn_id not in player_games_cache:
                player_games_cache[q.espn_id] = ef.fetch_nba_player_season_games(q.espn_id)
            qg = [g for g in (player_games_cache[q.espn_id] or []) if g.team_espn_id == str(team_espn_id)]
            if len(qg) >= MIN_GAMES_EACH_SIDE and sum(g.minutes for g in qg) / len(qg) >= ROTATION_MINUTES:
                adj.key_questionable.append(label)
    return adj


def _injury_flags(team_name: str, adj: TeamInjuryAdjustment) -> list[str]:
    flags = [f"{team_name}: osäker - {q}" for q in adj.questionable]
    flags += [f"{team_name}: skadejusterat - {q}" for q in adj.quantified]
    return flags


def mode_live_nba(
    db: DatabaseManager, bankroll_sek: float, stat_api_key: Optional[str],
    telegram_token: Optional[str] = None, telegram_chat_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    """Live-analys för NBA. SKADOR (2026-11-30): ESPN:s skadelista kvantifieras per lag i
    src/models/nba_injuries.py (lagets egna ratings med/utan spelaren i samma 30-matchersurval, bara
    för den andel av urvalet han spelade) och förs in som justerad ORtg/DRtg + bredare osäkerhet.
    En rotationsspelare som är borta men nästan aldrig missat en match går inte att skatta -> matchen
    hoppas över (skipped_unquantified_injury), gissas aldrig.

    ETAPP 3: ALLA marknader/linjer hos Kambi (moneyline båda lagen, varje spread- och total-linje
    inkl. alt-linjer) bedöms; bet_selector väljer högst ett sid-spel och ett total-spel per match.
    a = hemmalaget, b = bortalaget (ESPN:s home/away - Kambis egen ordning används inte)."""
    now = now or datetime.now(timezone.utc)
    counts = {"analyzed": 0, "skipped_unresolved_team": 0, "skipped_no_stats": 0,
             "skipped_no_odds": 0, "suggested": 0, "shadow": 0, "lines_evaluated": 0,
             "skipped_unquantified_injury": 0, "skipped_no_injury_data": 0}
    if not stat_api_key:
        log.warning("live (NBA): STAT_API_KEY saknas - NBA-analys hoppas över helt.")
        return counts

    season_id = stat_nba.current_nba_season_id(now)
    league_avg = db.get_nba_league_averages(season_id)
    if league_avg is None:
        log.warning("live (NBA): inget ligasnitt sparat för säsong %d (kör --mode update-db först) "
                   "- hoppar över.", season_id)
        return counts
    regression = db.get_nba_regression(season_id)
    if regression is None:
        # Råa tidiga säsongssnitt är bevisat felkalibrerade (se src/models/nba_regression.py) - hellre
        # ingen NBA-analys än en som vi vet överskattar skillnaden mellan lagen.
        log.warning("live (NBA): ingen regression mot ligasnittet sparad för säsong %d (kör --mode "
                    "update-db) - hoppar över.", season_id)
        counts["skipped_no_regression"] = 1
        return counts
    # Ligasnitt över SAMMA urval som lagens snitt (validerat i walk-forward-backtestet). Saknas det
    # (äldre rad före denna ändring) används det senaste stickprovet - dokumenterat, loggat.
    lg_pace = regression.get("sample_pace") or league_avg["avg_pace"]
    lg_ortg = regression.get("sample_ortg") or league_avg["avg_ortg"]
    if not regression.get("sample_pace"):
        log.warning("live (NBA): urvalsbaserat ligasnitt saknas (kör --mode update-db) - använder senaste stickprovet.")
    base_margin_sd = regression.get("margin_sd") or MARGIN_SD
    base_total_sd = regression.get("total_sd") or TOTAL_SD
    if not regression.get("margin_sd"):
        log.warning("live (NBA): ingen uppmätt felspridning ännu (för få matcher) - använder %.1f/%.1f.",
                    MARGIN_SD, TOTAL_SD)
    reg_o = RegressionParams(tau2=regression["tau2_ortg"], sigma2=regression["sigma2_ortg"])
    reg_d = RegressionParams(tau2=regression["tau2_drtg"], sigma2=regression["sigma2_drtg"])
    # Prior för en enskild spelares effekt = uppmätt sann spridning mellan hela lag (nba_injuries.py).
    prior_var = {"ortg": reg_o.tau2, "drtg": reg_d.tau2, "net": reg_o.tau2 + reg_d.tau2,
                 "sum": reg_o.tau2 + reg_d.tau2}

    try:
        upcoming = ef.fetch_upcoming_matches("nba", now, window_hours=36)
    except Exception:
        log.exception("live (NBA): fel vid hämtning av kommande matcher - avbryter.")
        return counts
    random_delay()

    try:
        kambi_matches = kambi.fetch_matches("nba")
    except Exception:
        log.exception("live (NBA): fel vid hämtning av Kambi-odds - fortsätter utan odds.")
        kambi_matches = {}

    # ESPN:s skadelista (en gång per körning). Misslyckas hämtningen vet vi INTE vilka som är
    # skadade -> ingen NBA-analys alls (att räkna med fulla trupper vore en gissning).
    # Andra, oberoende källa: Basketball-Reference (verifierad live 2026-11-30). Lägger till spelare som
    # ESPN saknar (som riskflagga - utan återkomstdatum vet vi inte om ett "Out" fortfarande gäller)
    # och ERSÄTTER ESPN helt om ESPN:s lista inte går att hämta (då slås ESPN-id upp via lagets trupp).
    injury_reports = ef.fetch_nba_injuries()
    bbref_reports = ef.fetch_bbref_injuries()
    if not injury_reports and not bbref_reports:
        log.warning("live (NBA): varken ESPN:s eller Basketball-References skadelista kunde hämtas - "
                    "NBA-analys hoppas över.")
        counts["skipped_no_injury_data"] = len(upcoming)
        return counts
    if not injury_reports:
        log.warning("live (NBA): ESPN:s skadelista saknas - använder Basketball-Reference (%d poster).",
                    len(bbref_reports))
    injuries_by_team, bbref_only = merge_injury_sources(injury_reports, bbref_reports)
    # Tredje källan (2026-11-30): sena besked från @UnderdogNBA - kan bara SKÄRPA en status (se
    # src/agents/nba_news_injuries.py). Faller bryggan bort gäller ESPN + Basketball-Reference som förut.
    try:
        news_injuries = parse_news(fetch_google_news_x_bridge())
    except Exception:
        log.exception("live (NBA): Underdog-nyheterna kunde inte läsas - fortsätter utan dem.")
        news_injuries = []
    player_games_cache: dict = {}
    # Delas mellan alla matcher/lag i denna körning: samma match (game_id) dyker annars upp i två
    # olika lags senaste-N-serier (t.ex. om de mötte varandra, eller om ett lag spelar flera
    # matcher i samma slate) och skulle annars hämtas från STAT-API på nytt varje gång.
    stats_cache: dict = stat_nba.PersistentStatsCache(db)   # avslutade matcher hämtas en gång, någonsin
    id_to_abbr = {tid: abbr for abbr, tid in stat_nba.TEAM_IDS.items()}

    for match in upcoming:
        try:
            if len(match.competitors) != 2:
                continue
            home = next((c for c in match.competitors if c.get("home_away") == "home"), None)
            away = next((c for c in match.competitors if c.get("home_away") == "away"), None)
            if home is None or away is None:
                continue
            home_abbr, away_abbr = resolve_nba_team(home["name"]), resolve_nba_team(away["name"])
            home_team_id = stat_nba.TEAM_IDS.get(home_abbr) if home_abbr else None
            away_team_id = stat_nba.TEAM_IDS.get(away_abbr) if away_abbr else None
            if home_team_id is None or away_team_id is None:
                counts["skipped_unresolved_team"] += 1
                continue

            game_day = _nba_game_day(match.start_time)
            home_games = stat_nba.fetch_team_games(home_team_id, season_id, stat_api_key)
            away_games = stat_nba.fetch_team_games(away_team_id, season_id, stat_api_key)
            home_raw = stat_nba.build_team_inputs(home_abbr, season_id, stat_api_key,
                                                  is_back_to_back=_played_day_before(home_games, game_day),
                                                  games=home_games, stats_cache=stats_cache)
            away_raw = stat_nba.build_team_inputs(away_abbr, season_id, stat_api_key,
                                                  is_back_to_back=_played_day_before(away_games, game_day),
                                                  games=away_games, stats_cache=stats_cache)
            if home_raw is None or away_raw is None:
                counts["skipped_no_stats"] += 1
                continue
            match_injuries, news_flags = injuries_by_team, {}
            if news_injuries:
                rosters = {}
                for abbr, comp in ((home_abbr, home), (away_abbr, away)):
                    if comp.get("id"):
                        key = ("roster", comp.get("id"))
                        if key not in player_games_cache:
                            player_games_cache[key] = ef.fetch_nba_roster(str(comp.get("id")))
                        if player_games_cache[key]:
                            rosters[abbr] = player_games_cache[key]
                if len(rosters) == 2:   # båda trupperna krävs - annars kan en spelare inte placeras säkert
                    try:
                        match_injuries, news_flags = apply_news(injuries_by_team, news_injuries, rosters, match.start_time)
                    except Exception:   # ett fel i nyhetslagret får aldrig fälla matchen - ESPN/BBRef gäller då
                        log.exception("live (NBA): Underdog-beskeden kunde inte tillämpas för %s - utan dem.", match.name)
                        match_injuries, news_flags = injuries_by_team, {}
                    n_news = sum(len(v) for v in news_flags.values())
                    if n_news:
                        counts["news_injuries"] = counts.get("news_injuries", 0) + n_news
                        log.info("live (NBA): %s - %d skadebesked från @UnderdogNBA: %s", match.name, n_news,
                                 "; ".join(f for v in news_flags.values() for f in v))
            adj = {side: _nba_team_injury_adjustment(abbr, comp.get("id"), tid, g, season_id, stat_api_key,
                                                     stats_cache, match_injuries, player_games_cache,
                                                     match.start_time, prior_var=prior_var)
                   for side, abbr, comp, tid, g in (("a", home_abbr, home, home_team_id, home_games),
                                                    ("b", away_abbr, away, away_team_id, away_games))}
            for side, abbr in (("a", home_abbr), ("b", away_abbr)):
                adj[side].questionable.extend(bbref_only.get(abbr, []))
            unquantified = adj["a"].unquantified + adj["b"].unquantified
            if unquantified:
                log.info("live (NBA): %s hoppas över - frånvaro som inte går att kvantifiera: %s",
                         match.name, "; ".join(unquantified))
                counts["skipped_unquantified_injury"] += 1
                _review_open_suggestions(db, match.event_id, [],
                                         f"rotationsspelare borta utan mätbar data: {'; '.join(unquantified)}",
                                         telegram_token, telegram_chat_id, counts)
                continue
            lg = lg_ortg   # ligans snitt-ORtg = snitt-DRtg (varje poäng är någons insläppta)

            def _regressed(raw: dict, a: TeamInjuryAdjustment) -> NbaTeamInputs:
                # 1) dra urvalets snitt mot ligasnittet (styrka ur ligans egen data), 2) skadejustering ovanpå
                return NbaTeamInputs(
                    pace_last10=raw["pace_last10"], pace_season=raw["pace_season"],
                    ortg=reg_o.shrink(raw["ortg"], lg, raw["n_games"]) + a.d_ortg,
                    drtg=reg_d.shrink(raw["drtg"], lg, raw["n_games"]) + a.d_drtg,
                    is_back_to_back=raw["is_back_to_back"])

            home_team, away_team = _regressed(home_raw, adj["a"]), _regressed(away_raw, adj["b"])
            pace_per100 = (team_pace(home_team) * team_pace(away_team)) / lg_pace / 100.0
            result = predict_nba_game(home_team, away_team, [], [], match.venue_city or "",
                                      lg_pace, lg_ortg,
                                      extra_margin_var=(adj["a"].var_net + adj["b"].var_net) * pace_per100 ** 2,
                                      extra_total_var=(adj["a"].var_sum + adj["b"].var_sum) * pace_per100 ** 2,
                                      base_margin_sd=base_margin_sd, base_total_sd=base_total_sd)
            injury_margin = (adj["a"].d_net - adj["b"].d_net) * pace_per100

            lines = kambi.find_lines(kambi_matches, home["name"], away["name"], "nba", near_time=match.start_time)
            if not lines:
                counts["skipped_no_odds"] += 1
                if kambi_matches:   # hämtningen fungerade - matchen är borttagen hos bolagen
                    _review_open_suggestions(db, match.event_id, [], "matchen finns inte längre hos bolagen",
                                             telegram_token, telegram_chat_id, counts)
                continue

            names = {"a": home["name"], "b": away["name"]}
            games = {"a": nba_recent_games(home_games, home_team_id, id_to_abbr),
                     "b": nba_recent_games(away_games, away_team_id, id_to_abbr)}
            logos = {"a": ef.nba_logo_url(home.get("abbr")), "b": ef.nba_logo_url(away.get("abbr"))}
            margin_kf = KeyFactor("Förväntad marginal (hemma)", result.margin, " poäng")
            injury_kf = KeyFactor("Skadejustering marginal (hemma)", injury_margin, " poäng")
            pace_kf = KeyFactor("Förväntad pace",
                                (team_pace(home_team) * team_pace(away_team)) / lg_pace)
            ctx = MatchContext(
                match_id=match.event_id, sport="nba", match_name=match.name, names=names,
                start_time=match.start_time.isoformat(), bankroll_sek=bankroll_sek,
                key_diagnostics={
                    "h2h": {"margin": margin_kf, "injury": injury_kf, "pace": pace_kf},
                    "spreads": {"margin": margin_kf, "injury": injury_kf, "pace": pace_kf},
                    "totals": {"total": KeyFactor("Förväntade poäng", result.exp_total_points, " poäng"),
                               "pace": pace_kf, "injury": injury_kf},
                },
                extra_risk_flags=(_injury_flags(home["name"], adj["a"]) + _injury_flags(away["name"], adj["b"])
                                  + [f"{home['name']}: {f}" for f in news_flags.get(home_abbr, [])]
                                  + [f"{away['name']}: {f}" for f in news_flags.get(away_abbr, [])]),
                sport_fatigue_note=("Blowout-risk flaggad - lugnare Q4 förväntas (totalen sänkt)."
                                    if result.blowout_risk else None),
                analysis_for=_nba_analysis_fn(names, games, logos, result),
            )
            decisions = evaluate_lines(lines, _nba_prob_fn(result), ctx)
            _snapshot_main_lines(db, decisions, home["name"])
            counts["analyzed"] += 1
            counts["lines_evaluated"] += len(decisions)
            selection = select_bets(decisions)
            key_q = adj["a"].key_questionable + adj["b"].key_questionable
            if key_q and selection.picks:
                # Osäker rotationsspelare: marknaden vet sannolikt mer än vi -> inget riktigt spel,
                # PASS-kandidaterna spåras istället som skuggspel (aldrig live).
                selection.notes.append(f"Osäkra rotationsspelare ({'; '.join(key_q)}) - inget riktigt spel, "
                                       "bara skuggspel.")
                counts["blocked_questionable"] = counts.get("blocked_questionable", 0) + 1
                selection.shadows += [d.model_copy(update={"stealth_status": "REJECT_LOW_EDGE", "shadow_reason": "questionable"})
                                      for d in selection.picks]
                selection.picks = []
            if not NBA_TOTALS_LIVE and any(d.market == "totals" for d in selection.picks):
                selection.shadows += [d.model_copy(update={"stealth_status": "REJECT_LOW_EDGE", "shadow_reason": "totals_off"})
                                      for d in selection.picks if d.market == "totals"]
                selection.picks = [d for d in selection.picks if d.market != "totals"]
                selection.notes.append("NBA-total endast skuggspel (ingen bevisad förmåga, se NBA_TOTALS_LIVE).")
            blocked = anomaly_block(decisions) or (f"osäker rotationsspelare: {'; '.join(key_q)}" if key_q else None)
            _review_open_suggestions(db, match.event_id, decisions, blocked, telegram_token, telegram_chat_id, counts,
                                     offered=_offered(lines, names))
            _record_selection(selection, db, telegram_token, telegram_chat_id, counts, f"NBA {match.event_id}")
        except Exception:
            log.exception("live (NBA): oväntat fel vid analys av match %s (%s) - hoppar över.",
                         match.event_id, match.name)
            counts["errors"] = counts.get("errors", 0) + 1
    return counts


# ------------------------------------------------------------------------------------------- NHL
# NHL (2026-12-01): BARA SKUGGSPEL per marknad tills modell mot marknad (line_snapshots, sport 'nhl')
# visar att modellen slår Kambis deviggade pris för JUST den marknaden (> 2 SE, >= 300 linjer) - samma
# bevisregel som props. Backtestet (CLAUDE.md avsnitt 22): moneyline/puckline slår baslinjen klart,
# totaler inte; puckline/totaler hade 2-4 procentenheters säsongsbunden snedvridning. Tom = allt skugga.
NHL_LIVE_MARKETS: set[str] = set()
NHL_HISTORY_DAYS = 500          # så långt bakåt NHL-matcher läses ur databasen (fönster + marginal)


def _nhl_team_index(records: list[dict]) -> dict[str, str]:
    """{normaliserat lagnamn: NHL-förkortning} - senaste namnet per förkortning vinner (flyttade lag)."""
    latest: dict[str, str] = {}
    for r in records:
        latest[r["home"]] = r.get("home_name") or latest.get(r["home"], "")
        latest[r["away"]] = r.get("away_name") or latest.get(r["away"], "")
    return {normalize_name(name): abbr for abbr, name in latest.items() if name}


def _nhl_recent_games(records: list[dict], abbr: str, n: int = 10) -> list:
    from src.analysis.recent_form import GameRow
    rows = []
    for r in reversed(records):
        if abbr not in (r["home"], r["away"]):
            continue
        home = r["home"] == abbr
        d = r["start_utc"][:10]
        own, opp = (r["final"][0], r["final"][1]) if home else (r["final"][1], r["final"][0])
        rows.append(GameRow(label=f"{d[8:10]}/{d[5:7]} {'vs' if home else '@'} {r['away'] if home else r['home']}",
                            own=int(own), opp=int(opp)))
        if len(rows) >= n:
            break
    return rows


def _nhl_goalie(comp: dict, abbr: str, fitted, roster_cache: dict) -> tuple[list[tuple[Optional[int], float]], Optional[str], list[str]]:
    """(målvaktsscenarier, namn, riskflaggor). ESPN:s troliga startmålvakt kopplas till NHL-id via lagets
    aktuella trupp (rapidfuzz >= 88 %). Okänd/okopplad -> blandning över lagets senaste starter."""
    from src.data_fetchers import nhl_api
    prob = comp.get("probable_goalie")
    team = comp.get("name", abbr)
    if prob and prob.get("name"):
        if abbr not in roster_cache:
            roster_cache[abbr] = nhl_api.fetch_goalies(abbr)
        cands = {normalize_name(g["name"]): str(g["id"]) for g in roster_cache[abbr]}
        hit = resolve_tennis_player(prob["name"], cands) if cands else None
        if hit:
            gid = int(hit[0])
            flags = [] if gid in fitted.coef["gk"] else [
                f"{team}: målvakt {prob['name']} saknar underlag i modellen (räknas som ligasnitt)"]
            return [(gid, 1.0)], prob["name"], flags
        return (fitted.goalie_mix(abbr) or [(None, 1.0)], None,
                [f"{team}: trolig startmålvakt {prob['name']} kunde inte kopplas till NHL-truppen"])
    return fitted.goalie_mix(abbr) or [(None, 1.0)], None, [f"{team}: ingen trolig startmålvakt hos ESPN ännu"]


def mode_live_nhl(
    db: DatabaseManager, bankroll_sek: float, telegram_token: Optional[str] = None,
    telegram_chat_id: Optional[str] = None, now: Optional[datetime] = None,
    fetch_upcoming=None, fetch_kambi=None, refresh_history: bool = True,
) -> dict[str, int]:
    """NHL: moneyline, puckline och totaler (inkl. förlängning/straffar) mot src/models/nhl_model.py.
    a = hemmalaget, b = bortalaget (ESPN:s home/away). En marknad som inte finns i NHL_LIVE_MARKETS ger
    bara skuggspel (skäl "unvalidated"); en okänd startmålvakt ger alltid bara skuggspel ("questionable")."""
    from src.data_fetchers import nhl_api
    from src.models import nhl_model
    now = now or datetime.now(timezone.utc)
    counts = {"analyzed": 0, "skipped_unresolved_team": 0, "skipped_no_odds": 0, "suggested": 0, "shadow": 0,
              "lines_evaluated": 0, "goalie_unknown": 0, "errors": 0}
    if refresh_history:
        try:   # gårdagens matcher in direkt (billigt: ett schemaanrop + bara nya matcher)
            nhl_api.update_nhl_games(db, (now - timedelta(days=3)).date(), now.date(), max_games=40)
        except Exception:
            log.exception("live (NHL): kunde inte uppdatera matchhistoriken - använder det som finns.")
    records = db.get_nhl_games(since_utc=(now - timedelta(days=NHL_HISTORY_DAYS)).isoformat())
    fitted = nhl_model.fit(records, now, nhl_model.LIVE_PARAMS)
    if fitted is None:
        log.warning("live (NHL): för lite matchhistorik (%d matcher) - kör --mode update-db.", len(records))
        counts["skipped_no_history"] = 1
        return counts
    try:
        upcoming = (fetch_upcoming or ef.fetch_upcoming_matches)("nhl", now, window_hours=36)
    except Exception:
        log.exception("live (NHL): fel vid hämtning av kommande matcher - avbryter.")
        return counts
    try:
        kambi_matches = (fetch_kambi or kambi.fetch_matches)("nhl")
    except Exception:
        log.exception("live (NHL): fel vid hämtning av Kambi-odds - fortsätter utan odds.")
        kambi_matches = {}
    team_index = _nhl_team_index(records)
    roster_cache: dict = {}
    for match in upcoming:
        try:
            home = next((c for c in match.competitors if c.get("home_away") == "home"), None)
            away = next((c for c in match.competitors if c.get("home_away") == "away"), None)
            if home is None or away is None:
                continue
            hit_h, hit_a = resolve_tennis_player(home["name"], team_index), resolve_tennis_player(away["name"], team_index)
            if hit_h is None or hit_a is None or hit_h[0] == hit_a[0]:
                counts["skipped_unresolved_team"] += 1
                continue
            h_abbr, a_abbr = hit_h[0], hit_a[0]
            hg, hg_name, hflags = _nhl_goalie(home, h_abbr, fitted, roster_cache)
            ag, ag_name, aflags = _nhl_goalie(away, a_abbr, fitted, roster_cache)
            goalie_unknown = hg_name is None or ag_name is None
            dist = fitted.distribution(h_abbr, a_abbr, hg, ag)
            lines = kambi.find_lines(kambi_matches, home["name"], away["name"], "nhl", near_time=match.start_time)
            if not lines:
                counts["skipped_no_odds"] += 1
                if kambi_matches:
                    _review_open_suggestions(db, match.event_id, [], "matchen finns inte längre hos bolagen",
                                             telegram_token, telegram_chat_id, counts)
                continue

            def prob(ln: kambi.MarketLine):
                if ln.market == "h2h":
                    return dist.h2h(ln.side)
                if ln.market == "spreads":
                    return dist.spread(ln.side, ln.line)
                return dist.total(ln.side, ln.line)

            names = {"a": home["name"], "b": away["name"]}
            games = {"a": _nhl_recent_games(records, h_abbr), "b": _nhl_recent_games(records, a_abbr)}
            logos = {"a": ef.team_logo_url("nhl", home.get("abbr")), "b": ef.team_logo_url("nhl", away.get("abbr"))}

            # Målvaktens effekt på MOTSTÅNDARENS förväntade mål (0-55 min) mot en ligasnittsmålvakt:
            # hemmamålvakten påverkar bortalagets mål (index 1), bortamålvakten hemmalagets (index 0).
            avg = fitted.expected_goals(h_abbr, a_abbr, None, None)
            gks = {}
            if hg_name is not None:
                gks["gk_home"] = KeyFactor(f"Målvakt {hg_name} (insläppta mot snittmålvakt)",
                                           fitted.expected_goals(h_abbr, a_abbr, hg[0][0], None)[1] - avg[1], " mål")
            if ag_name is not None:
                gks["gk_away"] = KeyFactor(f"Målvakt {ag_name} (insläppta mot snittmålvakt)",
                                           fitted.expected_goals(h_abbr, a_abbr, None, ag[0][0])[0] - avg[0], " mål")
            margin_kf = KeyFactor("Förväntad målskillnad (hemma)", dist.expected_margin_home, " mål")
            total_kf = KeyFactor("Förväntade mål totalt", dist.expected_total, " mål")

            def analysis(ln: kambi.MarketLine) -> dict:
                pick = "a" if ln.market == "totals" else ln.side
                opp = "b" if pick == "a" else "a"
                if ln.market == "totals":
                    expected = {"Förväntade mål (modell)": round(dist.expected_total, 2)}
                else:
                    m = dist.expected_margin_home if pick == "a" else -dist.expected_margin_home
                    expected = {f"Förväntad målskillnad {names[pick]} (modell)": round(m, 2)}
                payload = analysis_payload(ln.market, ln.side, ln.line, names[pick], names[opp],
                                           games[pick], games[opp], expected, unit="mål")
                payload["participants"] = [{"name": names[s], "logo": logos.get(s)} for s in ("a", "b")]
                payload["context"] = {"goalies": {"home": hg_name, "away": ag_name}}
                return payload

            ctx = MatchContext(
                match_id=match.event_id, sport="nhl", match_name=match.name, names=names,
                start_time=match.start_time.isoformat(), bankroll_sek=bankroll_sek,
                key_diagnostics={"h2h": {"margin": margin_kf, **gks}, "spreads": {"margin": margin_kf, **gks},
                                 "totals": {"total": total_kf, **gks}},
                extra_risk_flags=hflags + aflags, analysis_for=analysis,
            )
            decisions = evaluate_lines(lines, prob, ctx)
            _snapshot_main_lines(db, decisions, home["name"], now=now)
            counts["analyzed"] += 1
            counts["lines_evaluated"] += len(decisions)
            selection = select_bets(decisions)
            if goalie_unknown:
                counts["goalie_unknown"] += 1
            blocked_picks = [d for d in selection.picks if goalie_unknown or d.market not in NHL_LIVE_MARKETS]
            if blocked_picks:
                reason = "questionable" if goalie_unknown else "unvalidated"
                selection.shadows += [d.model_copy(update={"stealth_status": "REJECT_LOW_EDGE", "shadow_reason": reason})
                                      for d in blocked_picks]
                selection.notes.append("Okänd startmålvakt - bara skuggspel." if goalie_unknown
                                       else "NHL-marknaden är inte bevisad mot marknaden än (NHL_LIVE_MARKETS) - skuggspel.")
                selection.picks = [d for d in selection.picks if d not in blocked_picks]
            blocked = anomaly_block(decisions) or ("startmålvakten är inte känd" if goalie_unknown else None)
            _review_open_suggestions(db, match.event_id, decisions, blocked, telegram_token, telegram_chat_id, counts,
                                     offered=_offered(lines, names))
            _record_selection(selection, db, telegram_token, telegram_chat_id, counts, f"NHL {match.event_id}")
        except Exception:
            log.exception("live (NHL): oväntat fel vid analys av %s - hoppar över.", match.name)
            counts["errors"] += 1
    return counts


def _nhl_player_index(rows: list[dict]) -> tuple[dict[int, list[dict]], dict[str, dict[int, dict]]]:
    """(spelare -> rader i datumordning, lag -> {match-id: {"date", "players": {spelare: rad}}})."""
    hist: dict[int, list[dict]] = {}
    team_games: dict[str, dict[int, dict]] = {}
    for r in rows:
        hist.setdefault(r["player_id"], []).append(r)
        g = team_games.setdefault(r["team"], {}).setdefault(r["game_id"], {"date": r["game_date"], "players": {}})
        g["players"][r["player_id"]] = r
    return hist, team_games


def mode_live_nhl_props(
    db: DatabaseManager, bankroll_sek: float, telegram_token: Optional[str] = None,
    telegram_chat_id: Optional[str] = None, now: Optional[datetime] = None,
    fetch_upcoming=None, fetch_kambi=None, fetch_injuries=None, fetch_schedule=None, fetch_skaters=None,
    refresh: bool = True,
) -> dict[str, int]:
    """NHL-props: skott på mål + powerplay-poäng (src/props/nhl_pipeline.py). Allt skuggspel så länge
    NHL_PROPS_LIVE_MARKETS är tom. En saknad källa (Kambi, skadelista, NHL-schema/trupp) ger ingen analys
    för matchen - och därmed ingen indragning (ett avbrott är inget bevis mot ett spel)."""
    from src.data_fetchers import nhl_api, nhl_stats
    from src.props import nhl_pipeline as npp
    from src.props import pipeline as pp
    from src.props.kambi_props import NHL_PROP_CRITERIA, fetch_game_props
    from src.props.nhl_model import league_context
    now = now or datetime.now(timezone.utc)
    counts: dict[str, int] = {"games": 0, "lines": 0, "evaluated": 0, "unmatched_player": 0, "suggested": 0,
                              "shadow": 0, "snapshots": 0, "errors": 0}
    if refresh:
        try:
            nhl_stats.update_player_days(db, now=now, max_days=3)
        except Exception:
            log.exception("live (NHL-props): spelarstatistiken kunde inte uppdateras - använder det som finns.")
    rows = db.get_nhl_player_games(since_day=(now.date() - timedelta(days=NHL_HISTORY_DAYS)).isoformat())
    if not rows:
        counts["skipped_no_history"] = 1
        return counts
    try:
        upcoming = (fetch_upcoming or ef.fetch_upcoming_matches)("nhl", now, window_hours=36)
        kambi_matches = (fetch_kambi or kambi.fetch_matches)("nhl")
    except Exception:
        log.exception("live (NHL-props): kunde inte hämta matcher/odds - hoppar över.")
        return counts
    if not kambi_matches or not upcoming:
        return counts
    injuries = (fetch_injuries or ef.fetch_nhl_injuries)()
    if injuries is None:
        log.warning("live (NHL-props): ESPN:s skadelista saknas - ingen analys (fulla trupper vore en gissning).")
        counts["skipped_no_injury_data"] = len(upcoming)
        return counts
    hist, team_games = _nhl_player_index(rows)
    ctx = league_context(rows, now.date(), npp.LIVE_PARAMS)
    team_index = _nhl_team_index(db.get_nhl_games(since_utc=(now - timedelta(days=NHL_HISTORY_DAYS)).isoformat()))
    sched = (fetch_schedule or nhl_api.schedule_games)(now.date() - timedelta(days=1), now.date() + timedelta(days=2))
    skaters_of = fetch_skaters or nhl_api.fetch_skaters
    roster_cache: dict[str, list] = {}
    inj_by_team: dict[str, list[tuple[str, str]]] = {}
    for rep in injuries:
        inj_by_team.setdefault(normalize_name(rep.team_name), []).append((rep.player_name, rep.status))
    for match in upcoming:
        try:
            home = next((c for c in match.competitors if c.get("home_away") == "home"), None)
            away = next((c for c in match.competitors if c.get("home_away") == "away"), None)
            if home is None or away is None:
                continue
            hh, ah = resolve_tennis_player(home["name"], team_index), resolve_tennis_player(away["name"], team_index)
            if hh is None or ah is None:
                continue
            h_abbr, a_abbr = hh[0], ah[0]
            gid = next((g["id"] for g in sched if g["home"] == h_abbr and g["away"] == a_abbr
                        and abs(datetime.fromisoformat(g["start_utc"]) - match.start_time) <= timedelta(hours=6)), None)
            if gid is None:
                continue   # utan NHL-match-id kan spelet inte rättas - analyseras inte
            lines = fetch_game_props(kambi_matches, home["name"], away["name"], match.start_time,
                                     sport="nhl", criteria=NHL_PROP_CRITERIA)
            if not lines:
                continue
            for ab in (h_abbr, a_abbr):
                if ab not in roster_cache:
                    roster_cache[ab] = skaters_of(ab)
            if not roster_cache[h_abbr] or not roster_cache[a_abbr]:
                continue
            game = npp.NhlPropGame(
                espn_id=match.event_id, nhl_game_id=int(gid), name=match.name, start=match.start_time,
                home={"abbr": h_abbr, "name": home["name"], "espn_abbr": home.get("abbr")},
                away={"abbr": a_abbr, "name": away["name"], "espn_abbr": away.get("abbr")},
                lines=lines, rosters={"home": roster_cache[h_abbr], "away": roster_cache[a_abbr]},
                injuries={"home": inj_by_team.get(normalize_name(home["name"]), []),
                          "away": inj_by_team.get(normalize_name(away["name"]), [])})
            _record_dk_props(db, "nhlprops", match, lines, [home["id"], away["id"]], now, counts,
                             lambda n, g=game, gid=gid: (lambda h: f"{g.espn_id}:{h[1]}:{gid}" if h else None)(npp.match_player(n, g.rosters)))
            decisions, snapshots, reasons, gc = npp.evaluate_game(game, hist, team_games, ctx, bankroll_sek)
            counts["games"] += 1
            for k in ("lines", "evaluated", "unmatched_player"):
                counts[k] += gc.get(k, 0)
            if snapshots:
                db.upsert_line_snapshots(snapshots, now=now)
                counts["snapshots"] += len(snapshots)
            by_mid: dict[str, list] = {}
            for d in decisions:
                by_mid.setdefault(d.match_id, []).append(d)
            for row in db.get_props_rows_for_game(match.event_id, sport=npp.SPORT):
                if row["status"] != "SUGGESTED" or row.get("is_shadow"):
                    continue
                mid = row["match_id"]
                ds = by_mid.get(mid, [])
                if mid in gc["unpriced_ids"]:
                    continue
                if mid in gc["out_ids"]:
                    blocked = "spelaren är ute"
                elif not ds:
                    if not _line_gone(row, lines):
                        continue
                    blocked = None
                else:
                    blocked = {"questionable": "spelaren är osäker inför matchen",
                               "teammate_out": "ny frånvaro i laget (istiden omfördelas)"}.get(reasons.get(mid, ""))
                _review_open_suggestions(db, mid, ds, blocked, telegram_token, telegram_chat_id,
                                         counts, offered={(d.market, d.selection) for d in ds})
            existing = db.get_props_rows_for_game(match.event_id, sport=npp.SPORT)
            has_real = any(not r.get("is_shadow") for r in existing)
            has_shadow = any(r.get("is_shadow") for r in existing)
            quota_left = pp.PROPS_MAX_PER_DAY - pp.props_today(db, match.start_time)
            picks, shadows = pp.select_game(decisions, reasons, pp.in_bet_window(match.start_time, now), quota_left,
                                            live_markets=npp.NHL_PROPS_LIVE_MARKETS)
            for d in picks:
                if not has_real and suggest_bet(d, db, telegram_token=telegram_token,
                                                telegram_chat_id=telegram_chat_id) == "SUGGESTED":
                    counts["suggested"] += 1
            for d in shadows:
                if not has_shadow and not has_real and record_shadow(d, db) == "SHADOW":
                    counts["shadow"] += 1
        except Exception:
            log.exception("live (NHL-props): oväntat fel för %s - hoppar över matchen.", match.name)
            counts["errors"] += 1
    return counts


_SWE_ZONE = ZoneInfo("Europe/Stockholm")
SUMMARY_FALLBACK_AFTER = datetime.strptime("08:30", "%H:%M").time()
REGRESSION_MAX_AGE = 26   # timmar - äldre än ett dygn + marginal = den dagliga uppdateringen har uteblivit


def _send_daily_summary_once(db: DatabaseManager, telegram_token: str, telegram_chat_id: str) -> None:
    """Högst EN morgonsammanfattning per dygn (svensk tid) - kan anropas av update-db (GitHubs schema
    och Apps Scripts tickDaily) och av live-körningens självläkning utan att den skickas två gånger."""
    from src.notifications.daily_summary import send_daily_summary
    today_key = f"daily_summary_{datetime.now(_SWE_ZONE).strftime('%Y%m%d')}"
    if db.get_setting(today_key):
        log.info("daily-summary: redan skickad idag - hoppar över.")
        return
    ok = send_daily_summary(db, telegram_token, telegram_chat_id)
    if ok:
        db.set_setting(today_key, datetime.now(timezone.utc).isoformat())
    log.info("daily-summary: %s", "skickad" if ok else "kunde INTE skickas")


def _self_heal_before_live(db: DatabaseManager, stat_api_key: Optional[str], now: Optional[datetime] = None) -> None:
    """GitHubs concurrency-kö behåller bara EN väntande körning per grupp - en update-db (tickDaily) som
    köas medan en analys pågår kan ersättas av nästa tick5 och försvinna (granskningsfynd). Är NBA-
    regressionen äldre än REGRESSION_MAX_AGE räknar live-körningen därför om den själv (ligasnitt +
    regression - sekunder, all matchstatistik ligger redan i databasen). Tennisdatan uppdateras inte
    här (tung); en missad dag där påverkar bara Elo/form marginellt. Får aldrig stoppa körningen."""
    if not stat_api_key:
        return
    now = now or datetime.now(timezone.utc)
    try:
        season = stat_nba.current_nba_season_id(now)
        reg = db.get_nba_regression(season)
        from src.database.db_manager import parse_utc
        updated = parse_utc(reg.get("updated_at")) if reg else None
        if updated is not None and now - updated <= timedelta(hours=REGRESSION_MAX_AGE):
            return
        log.warning("Självläkning: NBA-regressionen är %s - räknar om den i live-körningen.",
                    "saknad" if updated is None else f"{(now - updated).total_seconds() / 3600:.0f} h gammal")
        stat_nba.update_nba_league_averages(db, stat_api_key)
        stat_nba.update_nba_regression(db, stat_api_key)
    except Exception:
        log.exception("Självläkning: kunde inte räkna om NBA-regressionen - fortsätter med det som finns.")


def _line_gone(row: dict, lines: list) -> bool:
    """Bolagen erbjuder inte längre spelarens linje i den marknaden (Kambi-hämtningen lyckades -
    `lines` är matchens aktuella utbud). Ett draget utbud är ett varningstecken, inget avbrott."""
    market = str(row.get("market", ""))[5:]
    name = str(row.get("selection", "")).rsplit(" över ", 1)[0].rsplit(" under ", 1)[0]
    return not any(ln.market == market and normalize_name(ln.player) == normalize_name(name) for ln in lines)


def mode_live_props(
    db: DatabaseManager, bankroll_sek: float, telegram_token: Optional[str] = None,
    telegram_chat_id: Optional[str] = None, now: Optional[datetime] = None,
) -> dict[str, int]:
    """Player props (src/props/pipeline.py - se dess moduldocstring för stealth och bevisregeln).
    Delar skadekällorna med NBA (ESPN + Basketball-Reference + @UnderdogNBA). Ett fel för en match
    stoppar aldrig resten; en saknad källa (Kambi, skadelistor) ger ingen analys alls - och därmed
    heller ingen indragning (ett avbrott är inget bevis mot ett spel)."""
    from src.props import pipeline as pp
    from src.props.nba_model import project_player, teammate_adjustment
    from src.props.nba_stats import cached_player_games
    now = now or datetime.now(timezone.utc)
    counts: dict[str, int] = {"games": 0, "lines": 0, "evaluated": 0, "unmatched_player": 0, "suggested": 0,
                              "shadow": 0, "snapshots": 0, "errors": 0}
    try:
        upcoming = ef.fetch_upcoming_matches("nba", now, window_hours=36)
        kambi_matches = kambi.fetch_matches("nba")
    except Exception:
        log.exception("live (props): kunde inte hämta matcher/odds - hoppar över props.")
        return counts
    if not kambi_matches:
        return counts
    injury_reports, bbref_reports = ef.fetch_nba_injuries(), ef.fetch_bbref_injuries()
    if not injury_reports and not bbref_reports:
        log.warning("live (props): inga skadelistor - props analyseras inte (fulla trupper vore en gissning).")
        counts["skipped_no_injury_data"] = len(upcoming)
        return counts
    injuries_by_team, _bbref_only = merge_injury_sources(injury_reports, bbref_reports)
    try:
        news = parse_news(fetch_google_news_x_bridge())
    except Exception:
        news = []
    current, previous = pp.season_ids(now)
    gamelogs: dict[str, Optional[list]] = {}

    def games_of(pid: str):
        if pid not in gamelogs:
            cur = cached_player_games(db, pid, current, now=now)
            prev = cached_player_games(db, pid, previous, now=now)
            gamelogs[pid] = None if cur is None and prev is None else sorted(
                {g.game_id: g for g in (prev or []) + (cur or [])}.values(), key=lambda g: g.date)
        return gamelogs[pid]

    rosters_cache: dict[str, list] = {}
    for match in upcoming:
        try:
            home = next((c for c in match.competitors if c.get("home_away") == "home"), None)
            away = next((c for c in match.competitors if c.get("home_away") == "away"), None)
            if home is None or away is None or not home.get("id") or not away.get("id"):
                continue
            lines = pp.fetch_game_props(kambi_matches, home["name"], away["name"], match.start_time)
            if not lines:
                continue
            for c in (home, away):
                if c["id"] not in rosters_cache:
                    rosters_cache[c["id"]] = ef.fetch_nba_roster(str(c["id"]))
            rosters = {"home": rosters_cache[home["id"]], "away": rosters_cache[away["id"]]}
            if not rosters["home"] or not rosters["away"]:
                continue
            abbr = {"home": resolve_nba_team(home["name"]), "away": resolve_nba_team(away["name"])}
            _record_dk_props(db, "props", match, lines, [home["id"], away["id"]], now, counts,
                             lambda n, m=match, r=rosters: (lambda h: f"{m.event_id}:{h[1]}" if h else None)(pp.match_player(n, r)))
            injuries = {s: list(injuries_by_team.get(abbr[s], [])) for s in ("home", "away")}
            if news and abbr["home"] and abbr["away"]:
                merged, _flags = apply_news(injuries_by_team, news,
                                            {abbr["home"]: rosters["home"], abbr["away"]: rosters["away"]}, match.start_time)
                injuries = {s: merged.get(abbr[s], injuries[s]) for s in ("home", "away")}
            game = pp.GameInputs(match_id=match.event_id, name=match.name, start=match.start_time,
                                 home={"id": home["id"], "name": home["name"], "abbr": home.get("abbr")},
                                 away={"id": away["id"], "name": away["name"], "abbr": away.get("abbr")},
                                 lines=lines, rosters=rosters, injuries=injuries)
            decisions, snapshots, reasons, gc = pp.evaluate_game(game, project_player, games_of, bankroll_sek, now,
                                                                 adjust=teammate_adjustment)
            counts["games"] += 1
            for k in ("lines", "evaluated", "unmatched_player"):
                counts[k] += gc.get(k, 0)
            if snapshots:
                db.upsert_line_snapshots(snapshots, now=now)
                counts["snapshots"] += len(snapshots)
            # Öppna props-förslag i matchen prövas mot den nya analysen (samma regler som övriga spel).
            by_mid: dict[str, list] = {}
            for d in decisions:
                by_mid.setdefault(d.match_id, []).append(d)
            for row in db.get_props_rows_for_game(match.event_id):
                if row["status"] != "SUGGESTED" or row.get("is_shadow"):
                    continue
                mid = row["match_id"]
                ds = by_mid.get(mid, [])
                if mid in gc["unpriced_ids"]:
                    continue        # data saknas (t.ex. ESPN-avbrott) - inget bevis mot spelet
                if mid in gc["out_ids"]:
                    blocked = "spelaren är ute"
                elif not ds:
                    if not _line_gone(row, lines):
                        continue    # linjen finns men spelaren kunde inte placeras - inget bevis
                    blocked = None  # bolagen har dragit linjen -> withdraw_reason: "linjen finns inte längre"
                else:
                    blocked = {"questionable": "spelaren är osäker inför matchen",
                               "teammate_out": "ny frånvaro i laget (minuterna omfördelas)"}.get(reasons.get(mid, ""))
                _review_open_suggestions(db, mid, ds, blocked, telegram_token, telegram_chat_id,
                                         counts, offered={(d.market, d.selection) for d in ds})
            existing = db.get_props_rows_for_game(match.event_id)
            has_real = any(not r.get("is_shadow") for r in existing)
            has_shadow = any(r.get("is_shadow") for r in existing)
            quota_left = pp.PROPS_MAX_PER_DAY - pp.props_today(db, match.start_time)
            picks, shadows = pp.select_game(decisions, reasons, pp.in_bet_window(match.start_time, now), quota_left)
            for d in picks:
                if not has_real and suggest_bet(d, db, telegram_token=telegram_token,
                                                telegram_chat_id=telegram_chat_id) == "SUGGESTED":
                    counts["suggested"] += 1
            for d in shadows:
                if not has_shadow and not has_real and record_shadow(d, db) == "SHADOW":
                    counts["shadow"] += 1
        except Exception:
            log.exception("live (props): oväntat fel för %s - hoppar över matchen.", match.name)
            counts["errors"] += 1
    return counts


def _record_dk_props(db: DatabaseManager, sport: str, match, lines: list, team_ids: list, now: datetime,
                     counts: dict, resolve_mid) -> None:
    """Konsensusmotorn på props (src/agents/props_reference.py): Kambis props mot DraftKings, bara skuggläge och
    bevis. Ett fel här får aldrig stoppa props-analysen."""
    try:
        from src.agents import props_reference as pr
        c = pr.record_game(db, sport, match.event_id, match.start_time, lines, team_ids, resolve_mid, now)
        for k in ("paired", "other_line", "decisions", "dk_props"):
            counts[f"dk_{k}"] = counts.get(f"dk_{k}", 0) + c[k]
    except Exception:
        log.exception("DraftKings-props (%s %s): kunde inte läsas - props-analysen fortsätter.", sport, match.event_id)


def _record_health(db: DatabaseManager, nba_counts: dict, tennis_counts: dict,
                   telegram_token: Optional[str], telegram_chat_id: Optional[str],
                   nhl_counts: Optional[dict] = None) -> None:
    """Drifthälsa (src/notifications/health.py): logga körningen och larma via Telegram vid systemfel.
    Får aldrig stoppa körningen."""
    try:
        from src.notifications import health
        health.record_run(db, nba_counts, tennis_counts, nhl=nhl_counts)
        problems = health.detect_problems(nba_counts, tennis_counts, nhl_counts)
        if problems:
            log.warning("Drifthälsa: %s", [t for _, t in problems])
        if problems and telegram_token and telegram_chat_id:
            from src.notifications.telegram_sender import TELEGRAM_API
            from src.sheets_sync.webhook_sender import http_post_json
            health.alert(db, problems, lambda text: http_post_json(
                TELEGRAM_API.format(token=telegram_token, method="sendMessage"),
                {"chat_id": telegram_chat_id, "text": text}) is not None)
    except Exception:
        log.exception("Drifthälsa: kunde inte logga/larma - påverkar inte analysen.")


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="BettMoto - kvantitativ sportbettingmotor")
    parser.add_argument("--mode", choices=["live", "grade", "update-db", "process-taken", "build-site", "poll-telegram", "daily-summary", "ref-report", "manual-grade"], required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    db = DatabaseManager()
    bankroll_sek = float(os.environ.get("BANKROLL_SEK", "10000"))
    webhook_url = os.environ.get("GOOGLE_SHEETS_WEBHOOK_URL") or None
    webhook_secret = os.environ.get("WEBHOOK_SHARED_SECRET") or None
    live_tennis_api_key = os.environ.get("LIVE_TENNIS_API") or None
    stat_api_key = os.environ.get("STAT_API_KEY") or None
    telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN") or None
    telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID") or None

    if webhook_url and not webhook_secret and args.mode in ("grade", "process-taken", "poll-telegram"):
        # Bara lägen som faktiskt POSTar till Apps Script - build-site får URL:en enbart för sajtens
        # "Ta spelet"-knapp och har medvetet inte den delade hemligheten.
        log.warning("GOOGLE_SHEETS_WEBHOOK_URL är satt men WEBHOOK_SHARED_SECRET saknas - Apps "
                   "Script-sidan (FAS 6) avvisar då alla webhook-anrop (401/forbidden).")

    if args.mode == "update-db":
        mode_update_db(db, stat_api_key=stat_api_key)
    elif args.mode == "grade":
        mode_grade(db, webhook_url, webhook_secret=webhook_secret,
                   telegram_token=telegram_token, telegram_chat_id=telegram_chat_id)
    elif args.mode == "process-taken":
        # Fyllda av .github/workflows/bet-taken.yml från repository_dispatch:s client_payload -
        # inte vanliga driftsinställningar, så egna miljövariabler (inte argparse-flaggor):
        # kommandot körs bara maskinellt, aldrig av användaren för hand.
        sport = os.environ.get("TAKE_SPORT")
        match_id = os.environ.get("TAKE_MATCH_ID")
        market = os.environ.get("TAKE_MARKET")
        selection = os.environ.get("TAKE_SELECTION")
        if not all([sport, match_id, market, selection]):
            log.error("process-taken: TAKE_SPORT/TAKE_MATCH_ID/TAKE_MARKET/TAKE_SELECTION måste alla vara satta.")
            return
        mode_process_taken(db, sport, match_id, market, selection, webhook_url,
                           webhook_secret=webhook_secret, telegram_token=telegram_token,
                           telegram_chat_id=telegram_chat_id)
    elif args.mode == "live":
        _self_heal_before_live(db, stat_api_key)
        tennis_counts = mode_live_tennis(db, bankroll_sek, telegram_token=telegram_token,
                                         telegram_chat_id=telegram_chat_id, live_tennis_api_key=live_tennis_api_key)
        log.info("live (tennis): %s", tennis_counts)
        nba_counts = mode_live_nba(db, bankroll_sek, stat_api_key=stat_api_key,
                                   telegram_token=telegram_token, telegram_chat_id=telegram_chat_id)
        log.info("live (NBA): %s", nba_counts)
        try:
            log.info("live (props): %s", mode_live_props(db, bankroll_sek, telegram_token=telegram_token,
                                                          telegram_chat_id=telegram_chat_id))
        except Exception:
            log.exception("live (props): oväntat fel - NBA/tennis påverkas inte.")
        try:
            nhl_counts = mode_live_nhl(db, bankroll_sek, telegram_token=telegram_token,
                                       telegram_chat_id=telegram_chat_id)
        except Exception:
            log.exception("live (NHL): oväntat fel - övriga sporter påverkas inte.")
            nhl_counts = {"errors": 1}
        log.info("live (NHL): %s", nhl_counts)
        try:
            log.info("live (NHL-props): %s", mode_live_nhl_props(db, bankroll_sek, telegram_token=telegram_token,
                                                                  telegram_chat_id=telegram_chat_id))
        except Exception:
            log.exception("live (NHL-props): oväntat fel - övriga sporter påverkas inte.")
        try:   # konsensusmotorn (fas A+B): Kambi mot skarpa referenser - oberoende av modellerna
            from src.agents.reference_shadow import collect
            log.info("live (konsensusmotorn): %s", collect(db, bankroll_sek=bankroll_sek, telegram_token=telegram_token,
                                                            telegram_chat_id=telegram_chat_id))
        except Exception:
            log.exception("live (konsensusmotorn): oväntat fel - övriga sporter påverkas inte.")
        _record_health(db, nba_counts, tennis_counts, telegram_token, telegram_chat_id, nhl_counts=nhl_counts)
        # Självläkning: kom ingen morgonsammanfattning (update-db kan ha kastats av GitHubs kö - en ny
        # väntande körning i samma concurrency-grupp ersätter den gamla), skickar live-körningen den.
        if telegram_token and telegram_chat_id and datetime.now(_SWE_ZONE).time() >= SUMMARY_FALLBACK_AFTER:
            try:   # reserv - får aldrig fälla en annars lyckad live-körning
                _send_daily_summary_once(db, telegram_token, telegram_chat_id)
            except Exception:
                log.exception("Reservsammanfattningen kunde inte skickas - försöker igen nästa körning.")
    elif args.mode == "ref-report":
        from src.agents.reference_shadow import clv_report, collect
        if os.environ.get("REF_COLLECT") == "1":
            log.info("referenser: %s", collect(db))
        log.info("referensrapport: %s", json.dumps(clv_report(db), ensure_ascii=False))
        from src.agents.reference_shadow import track_report
        log.info("fördröjning (fotboll): %s", json.dumps(track_report(db), ensure_ascii=False))
    elif args.mode == "manual-grade":
        mode_manual_grade(db, webhook_url, webhook_secret, telegram_token, telegram_chat_id)
    elif args.mode == "build-site":
        mode_build_site(db, webhook_url=webhook_url, take_secret=os.environ.get("TAKE_SECRET") or None)
    elif args.mode == "daily-summary":
        if not telegram_token or not telegram_chat_id:
            log.warning("daily-summary: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID saknas - hoppar över.")
        else:
            _send_daily_summary_once(db, telegram_token, telegram_chat_id)
    elif args.mode == "poll-telegram":
        if not telegram_token or not telegram_chat_id:
            log.warning("poll-telegram: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID saknas - hoppar över.")
        else:
            counts = mode_poll_telegram(db, telegram_token, telegram_chat_id, webhook_url, webhook_secret=webhook_secret)
            log.info("poll-telegram: %s", counts)


if __name__ == "__main__":
    main()
