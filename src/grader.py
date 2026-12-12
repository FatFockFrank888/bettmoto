"""Grader (FAS 5): rättar PENDING-spel mot ESPN:s facit när matchen är avslutad.

Antagande (dokumenterat, inte i master-specen men nödvändigt för att kunna slå upp facit): `match_id`
i analyzed_matches SKA vara ESPN:s egna competition-id (samma `id` som espn_fetcher/odds_fetcher ser),
satt av den kod som anropar decision_engine/webhook_sender (main.py, FAS 5 punkt 4). Det ger ett
exakt, otvetydigt facit-uppslag utan att gissa vilken match en text-sträng syftar på.

Tennis-specialfall (master-specen):
  - Walkover (WO): status Void, profit 0 SEK (matchen spelades aldrig).
  - Retirement (RET): status Void MED en riskflagga-notis - olika spelbolag har olika regler för
    avbrutna matcher (1-bolls- vs fullmatchsregel). Vi GISSAR ALDRIG vilken regel som gäller hos
    användarens eget spelbolag - Void + tydlig notis, användaren dubbelkollar själv.

ETAPP 3 (2026-11-30): ALLA tre marknader graderas - h2h (vinnare), spreads (sidans egna poäng/games
minus motståndarens + linjen) och totals (summan mot linjen). Linje och sida läses ur databasens
egna kolumner `line`/`pick` (sparade när förslaget skapades), aldrig tolkade ur en textsträng.
  - NBA: ESPN:s slutresultat per lag (`score`) - INKLUSIVE övertid, samma som Kambis marknader
    ("Including Overtime").
  - Tennis: summan av games per set ur ESPN:s `linescores` (ett vunnet tiebreak räknas som ett game,
    7-6 - verifierat live: `value` är games, tiebreak-poängen ligger separat i `tiebreak`). Samma
    konvention som bokmakarens total games/game handicap.
  - Exakt på linjen (heltalslinje) = push -> VOID, insatsen tillbaka (profit 0).
  - Walkover/Retirement -> VOID med notis för ALLA marknader (samma princip som tidigare).
NHL (2026-12-01): ESPN:s slutresultat (`score`) INKLUSIVE förlängning och straffläggningens avgörande
mål (verifierat live: UTA-NSH 6-5 "Final/SO") - samma som Kambis "Including Overtime and Penalty
Shootout"-marknader.
Skuggspel (status SHADOW) graderas på exakt samma sätt men BARA lokalt - inget GRADE-webhook-anrop,
de finns inte i Sheets. Förslag som aldrig togs innan matchstart sätts till EXPIRED.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from src.data_fetchers.espn_fetcher import TEAM_SPORTS, TENNIS_SINGLES_SLUG, scoreboard_url
from src.database.db_manager import DatabaseManager, parse_utc
from src.notifications.result_notifier import enqueue_result
from src.sheets_sync.webhook_sender import PostFn, http_post_json, send_grade_update
from src.utils.entity_resolver import normalize_name
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

GRADE_LOOKBACK_DAYS = 10   # hur långt bakåt vi letar efter PENDING-matchers facit
_PROP_SPORTS = ("props", "nhlprops", "soccer", "props_dk", "nhlprops_dk")   # egna rättare: src/props/grader.py, nhl_grader.py, src/soccer_grader.py


@dataclass(frozen=True)
class GradeOutcome:
    status: Literal["WON", "LOST", "VOID"]
    profit_sek: float
    note: Optional[str] = None


def _tennis_singles_comps(event: dict, tour: str) -> list[dict]:
    slug = TENNIS_SINGLES_SLUG[tour]
    out = []
    for grouping in event.get("groupings") or []:
        if (grouping.get("grouping") or {}).get("slug", grouping.get("slug")) != slug:
            continue
        out.extend(grouping.get("competitions") or [])
    return out


def _scan_completed_competitions(
    espn_sport: Literal["nba", "atp", "wta", "nhl"], match_ids: set[str], now: datetime,
    lookback_days: int = GRADE_LOOKBACK_DAYS, fetch: FetchJson = http_get_json,
) -> dict[str, dict]:
    """Letar igenom senaste `lookback_days` dagarnas ESPN-scoreboard efter AVSLUTADE matcher vars
    id finns i match_ids. Returnerar RÅ competition-dicts (status.type.description bevarad) - till
    skillnad från tennis_biometrics_loader/espn_fetcher som filtrerar bort walkovers för Elo-syften,
    behöver grading se just de fallen för att kunna sätta Void korrekt."""
    if not match_ids:
        return {}
    found: dict[str, dict] = {}
    for offset in range(lookback_days + 1):
        day = (now - timedelta(days=offset)).strftime("%Y%m%d")
        data = fetch(scoreboard_url(espn_sport, day))
        if data is None:
            continue
        for event in data.get("events") or []:
            comps = ((event.get("competitions") or []) if espn_sport in TEAM_SPORTS
                     else _tennis_singles_comps(event, espn_sport))
            for comp in comps:
                cid = str(comp.get("id"))
                if cid in match_ids and ((comp.get("status") or {}).get("type") or {}).get("completed"):
                    found[cid] = comp
        if len(found) >= len(match_ids):
            break
    return found


def _names_match(espn_name: str, selection: str) -> bool:
    a, b = normalize_name(espn_name), normalize_name(selection)
    if not a or not b:
        return False   # en tom sträng "matchar" ALDRIG - annars skulle ett ESPN-namn utan
                       # displayName (normaliserat till "") tyst räknas som samma spelare som
                       # vad som helst (verklig bugg, hittad av ett kontrollpass 2026-11-30).
    if a == b:
        return True
    loose = a in b or b in a
    if loose:
        log.info("Namnmatchning via delsträng ('%s' ~ '%s') - inte exakt, granska om osäker.", a, b)
    return loose


def _grade_h2h_winner(comp: dict, selection: str, odds: float, stake_sek: float) -> GradeOutcome:
    """VIKTIGT: kollar att `selection` faktiskt är EN AV matchens två deltagare innan den graderas
    som vunnen/förlorad. Ett namn som inte matchar NÅGON av dem (t.ex. en stavningsskillnad mellan
    oddskällan och ESPN, "Alex Zverev" vs "Alexander Zverev") gav tidigare tyst LOST - en verklig
    bugg hittad av ett kontrollpass 2026-11-30. Nu: VOID + tydlig notis istället för att gissa."""
    names: list[tuple[str, bool]] = []   # (visningsnamn, är_vinnare)
    for c in comp.get("competitors") or []:
        if not isinstance(c, dict):
            continue
        name = (c.get("athlete") or {}).get("displayName") or (c.get("team") or {}).get("displayName")
        if name:
            names.append((name, c.get("winner") is True))
    if not any(is_winner for _, is_winner in names):
        return GradeOutcome(status="VOID", profit_sek=0.0, note="Ingen vinnare kunde avgöras i ESPN-datan.")
    matched = [(name, is_winner) for name, is_winner in names if _names_match(name, selection)]
    if not matched:
        return GradeOutcome(
            status="VOID", profit_sek=0.0,
            note=f"'{selection}' matchar ingen av matchens deltagare enligt ESPN "
                f"({', '.join(n for n, _ in names)}) - troligen ett namnavvikelse mellan "
                "oddskälla och ESPN. Granska manuellt istället för att gissa.",
        )
    if len(matched) > 1:
        # Delsträngsmatchning kan träffa BÅDA deltagarna (t.ex. enbart efternamn "Williams" i en match mellan
        # två Williams). Ett exakt namn går först; är det fortfarande tvetydigt graderas inget - VOID + notis.
        exact = [m for m in matched if normalize_name(m[0]) == normalize_name(selection)]
        if len(exact) == 1:
            matched = exact
        else:
            return GradeOutcome(
                status="VOID", profit_sek=0.0,
                note=f"'{selection}' matchar flera deltagare ({', '.join(n for n, _ in matched)}) - "
                    "tvetydigt namn, graderas inte på gissning. Granska manuellt.",
            )
    _, selection_won = matched[0]
    if selection_won:
        return GradeOutcome(status="WON", profit_sek=stake_sek * (odds - 1.0))
    return GradeOutcome(status="LOST", profit_sek=-stake_sek)


def _tennis_void_reason(comp: dict) -> Optional[GradeOutcome]:
    description = str(((comp.get("status") or {}).get("type") or {}).get("description", "")).lower()
    if any(w in description for w in ("walkover", "w/o", "default")):
        return GradeOutcome(status="VOID", profit_sek=0.0, note="Walkover - matchen spelades aldrig.")
    if "retir" in description:
        return GradeOutcome(
            status="VOID", profit_sek=0.0,
            note="Retirement (RET) satt till Void. Spelbolag har olika regler för avbrutna matcher "
                "(1-bolls- vs fullmatchsregel) - dubbelkolla ditt spelbolags regelverk manuellt.",
        )
    return None


def _grade_tennis_competition(comp: dict, selection: str, odds: float, stake_sek: float) -> GradeOutcome:
    return _tennis_void_reason(comp) or _grade_h2h_winner(comp, selection, odds, stake_sek)


def _competitor_points(comp: dict, sport: str) -> Optional[list[tuple[str, int]]]:
    """[(namn, poäng)] för matchens två deltagare - NBA: slutpoäng inkl. övertid; tennis: summa games
    över alla set. None om något saknas eller är oläsbart (graderas då inte - gissas aldrig)."""
    out: list[tuple[str, int]] = []
    for c in comp.get("competitors") or []:
        if not isinstance(c, dict):
            return None
        name = (c.get("athlete") or {}).get("displayName") or (c.get("team") or {}).get("displayName")
        if not name:
            return None
        try:
            if sport in TEAM_SPORTS:     # NHL: inkl. straffläggningens avgörande mål
                points = int(float(c.get("score")))
            else:
                sets = c.get("linescores") or []
                if not sets:
                    return None
                games = [int(float(s["value"])) for s in sets]
                # Ett vanligt set har högst 7 games (7-6/7-5). Ett värde > 7 betyder att ESPN
                # redovisat t.ex. ett 10-poängs match-tiebreak som eget "set" (10-8) - att summera
                # det som 18 games vore fel, så matchen graderas inte automatiskt (gissas aldrig).
                if any(g > 7 for g in games):
                    return None
                points = sum(games)
        except (TypeError, ValueError, KeyError):
            return None
        out.append((name, points))
    if len(out) != 2:
        return None
    if sport not in TEAM_SPORTS:
        n_sets = [len(c.get("linescores") or []) for c in comp.get("competitors") or []]
        if n_sets[0] != n_sets[1]:
            return None
    return out


def _settle(value: float, odds: float, stake_sek: float, push_note: str) -> GradeOutcome:
    """value > 0 vinst, == 0 push (insatsen tillbaka), < 0 förlust."""
    if abs(value) < 1e-9:
        return GradeOutcome(status="VOID", profit_sek=0.0, note=push_note)
    if value > 0:
        return GradeOutcome(status="WON", profit_sek=stake_sek * (odds - 1.0))
    return GradeOutcome(status="LOST", profit_sek=-stake_sek)


def _grade_line_market(comp: dict, bet: dict) -> Optional[GradeOutcome]:
    """spreads/totals. None = kan inte graderas (saknad linje/poäng) - lämnas oförändrad."""
    line = bet.get("line")
    if line is None:
        return None
    pts = _competitor_points(comp, bet["sport"])
    if pts is None:
        return None
    odds, stake = bet["odds"], bet["stake_sek"]
    if bet["market"] == "totals":
        pick = (bet.get("pick") or bet["selection"].split(" ")[0]).lower()
        if pick not in ("over", "under"):
            return None
        total = pts[0][1] + pts[1][1]
        diff = total - line if pick == "over" else line - total
        return _settle(diff, odds, stake, f"Push: totalen landade exakt på {line:g}.")
    pick = bet.get("pick") or ""
    matched = [i for i, (name, _) in enumerate(pts) if _names_match(name, pick)]
    if len(matched) != 1:
        return GradeOutcome(status="VOID", profit_sek=0.0,
                            note=f"'{pick}' kunde inte entydigt kopplas till matchens deltagare "
                                 f"({', '.join(n for n, _ in pts)}) - granska manuellt.")
    own, opp = pts[matched[0]][1], pts[1 - matched[0]][1]
    return _settle(own - opp + line, odds, stake, f"Push: marginalen landade exakt på linjen {line:+g}.")


def grade_bet(comp: dict, bet: dict) -> Optional[GradeOutcome]:
    """Ett spel (databasrad) mot en avslutad ESPN-match. None = inte graderbart just nu."""
    if bet["sport"] not in TEAM_SPORTS:
        void = _tennis_void_reason(comp)
        if void is not None:
            return void
    if bet["market"] == "h2h":
        return _grade_h2h_winner(comp, bet.get("pick") or bet["selection"], bet["odds"], bet["stake_sek"])
    return _grade_line_market(comp, bet)


def _sport_totals(db: DatabaseManager):
    """Resultat hittills per sport (samma uträkning som sajtens Bokföring) - för resultatbeskedet."""
    def fn(sport: str) -> dict:
        from src.site_export import ledger
        rows = [r for r in db.get_recent_analyzed_matches(sport=sport, limit=1000)
                if not r.get("is_shadow") and r["status"] not in ("EXPIRED", "WITHDRAWN")]
        return ledger(rows)["total"]
    return fn


def grade_pending_bets(
    db: DatabaseManager, now: Optional[datetime] = None, fetch: FetchJson = http_get_json,
    webhook_url: Optional[str] = None, post: PostFn = http_post_json, webhook_secret: Optional[str] = None,
) -> dict[str, int]:
    """Rättar PENDING-spel (alla marknader) och SHADOW-skuggspel mot ESPN. Skickar action:'GRADE'
    till Sheets för varje graderat RIKTIGT spel om webhook_url anges - aldrig för skuggspel (de finns
    inte i Sheets). Sätter också ej tagna förslag vars match startat till EXPIRED."""
    now = now or datetime.now(timezone.utc)
    counts = {"graded": 0, "graded_shadow": 0, "ungradeable_market": 0, "not_found": 0,
              "expired": db.expire_stale_suggestions(now)}
    # Player props rättas av src/props/grader.py (box score per spelare) - inte här.
    pending = [r for r in db.get_matches_by_status("PENDING") + db.get_matches_by_status("SHADOW")
               if r.get("sport") not in _PROP_SPORTS]
    # Ej tagna/indragna förslag rättas också (hypotetiskt utfall, src/suggestion_ledger.py) - de är botens
    # rekommendationer även om användaren inte tog dem.
    untaken = [r for r in db.get_untaken_to_grade() if r.get("sport") not in _PROP_SPORTS
               and (st := parse_utc(r.get("start_time"))) is not None
               and now - timedelta(days=GRADE_LOOKBACK_DAYS) <= st <= now]

    # Modell mot marknad: huvudlinjer vars match har startat rättas med samma logik (db.line_snapshots).
    snapshots = [r for r in db.get_line_snapshots(status="OPEN")
                 if r.get("sport") not in _PROP_SPORTS and (st := parse_utc(r.get("start_time"))) is not None
                 and now - timedelta(days=GRADE_LOOKBACK_DAYS) <= st <= now]
    ids_by_espn_sport: dict[str, set[str]] = {}
    for bet in pending + snapshots + untaken:
        if bet["sport"] in TEAM_SPORTS:
            ids_by_espn_sport.setdefault(bet["sport"], set()).add(bet["match_id"])
        else:
            ids_by_espn_sport.setdefault("atp", set()).add(bet["match_id"])
            ids_by_espn_sport.setdefault("wta", set()).add(bet["match_id"])

    comps: dict[str, dict] = {}
    for espn_sport, ids in ids_by_espn_sport.items():
        comps.update(_scan_completed_competitions(espn_sport, ids, now, fetch=fetch))

    for bet in pending:
        comp = comps.get(bet["match_id"])
        if comp is None:
            counts["not_found"] += 1
            continue
        outcome = grade_bet(comp, bet)
        if outcome is None:
            log.warning("Spel %s/%s/%s kunde inte graderas (saknad linje/poäng i datan) - lämnas %s.",
                        bet["match_id"], bet["market"], bet["selection"], bet["status"])
            counts["ungradeable_market"] += 1
            continue
        updated = db.update_match_result(bet["match_id"], bet["market"], bet["selection"],
                                         outcome.status, outcome.profit_sek)
        if not updated:
            # Kan i princip inte hända (raden kom precis från get_matches_by_status("PENDING")),
            # men räkna den inte som graderad om UPDATE av någon anledning inte träffade en rad.
            log.warning("update_match_result träffade ingen rad för %s/%s/%s - hoppar över.",
                       bet["match_id"], bet["market"], bet["selection"])
            counts["not_found"] += 1
            continue
        if outcome.note:
            log.info("Spel %s graderat %s: %s", bet["match_id"], outcome.status, outcome.note)
        if bet.get("is_shadow"):
            counts["graded_shadow"] += 1
            continue
        counts["graded"] += 1
        # Etapp 5: resultatbesked i Telegram - köas exakt här (raden har just gått PENDING -> avgjord,
        # så samma spel köas aldrig två gånger); skickas av main.mode_grade via flush_results.
        enqueue_result(db, bet, outcome.status, outcome.profit_sek, outcome.note, comp, totals_fn=_sport_totals(db))
        if webhook_url:
            sent = send_grade_update(bet["match_id"], bet["market"], bet["selection"], outcome.status,
                                     outcome.profit_sek, bet["sport"], webhook_url, post=post,
                                     secret=webhook_secret)
            if not sent:
                log.warning(
                    "GRADE-webhook misslyckades för %s/%s/%s (status=%s) - databasen är uppdaterad "
                    "men Sheets är nu UR SYNK för detta spel. Ingen automatisk retry - kontrollera "
                    "manuellt eller kör --mode grade igen (databasraden är redan WON/LOST/VOID, så "
                    "en enkel omkörning uppdaterar inte Sheets igen av sig själv).",
                    bet["match_id"], bet["market"], bet["selection"], outcome.status,
                )
                counts["grade_webhook_failed"] = counts.get("grade_webhook_failed", 0) + 1
    counts["graded_untaken"] = 0
    for r in untaken:
        comp = comps.get(r["match_id"])
        res = grade_bet(comp, r) if comp is not None else None
        if res is not None and db.set_hypothetical_result(r["match_id"], r["market"], r["selection"],
                                                          res.status, res.profit_sek):
            counts["graded_untaken"] += 1
    counts["graded_snapshots"] = 0
    for snap in snapshots:
        comp = comps.get(snap["match_id"])
        if comp is None:
            continue
        outcome = grade_bet(comp, {**snap, "stake_sek": 100.0})
        if outcome is not None:
            db.set_line_snapshot_status(snap["match_id"], snap["market"], snap["selection"], outcome.status)
            counts["graded_snapshots"] += 1
    return counts
