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

Begränsning (dokumenterad, inte gissad bort): bara h2h-marknaden graderas automatiskt. spreads/
totals kräver en numerisk linje som INTE lagras i dagens databasschema (bara `selection`-textsträngen)
- de lämnas PENDING med en räknare i returvärdet, istället för att gissa linjen ur en textsträng.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from src.data_fetchers.espn_fetcher import NBA_SCOREBOARD, TENNIS_SCOREBOARD, TENNIS_SINGLES_SLUG
from src.database.db_manager import DatabaseManager
from src.sheets_sync.webhook_sender import PostFn, http_post_json, send_grade_update
from src.utils.entity_resolver import normalize_name
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

GRADE_LOOKBACK_DAYS = 10   # hur långt bakåt vi letar efter PENDING-matchers facit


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
    espn_sport: Literal["nba", "atp", "wta"], match_ids: set[str], now: datetime,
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
        url = (NBA_SCOREBOARD.format(ymd=day) if espn_sport == "nba"
              else TENNIS_SCOREBOARD.format(tour=espn_sport, ymd=day))
        data = fetch(url)
        if data is None:
            continue
        for event in data.get("events") or []:
            comps = (event.get("competitions") or []) if espn_sport == "nba" else _tennis_singles_comps(event, espn_sport)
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
    _, selection_won = matched[0]
    if selection_won:
        return GradeOutcome(status="WON", profit_sek=stake_sek * (odds - 1.0))
    return GradeOutcome(status="LOST", profit_sek=-stake_sek)


def _grade_tennis_competition(comp: dict, selection: str, odds: float, stake_sek: float) -> GradeOutcome:
    description = str(((comp.get("status") or {}).get("type") or {}).get("description", "")).lower()
    if any(w in description for w in ("walkover", "w/o", "default")):
        return GradeOutcome(status="VOID", profit_sek=0.0, note="Walkover - matchen spelades aldrig.")
    if "retir" in description:
        return GradeOutcome(
            status="VOID", profit_sek=0.0,
            note="Retirement (RET) satt till Void. Spelbolag har olika regler för avbrutna matcher "
                "(1-bolls- vs fullmatchsregel) - dubbelkolla ditt spelbolags regelverk manuellt.",
        )
    return _grade_h2h_winner(comp, selection, odds, stake_sek)


def grade_pending_bets(
    db: DatabaseManager, now: Optional[datetime] = None, fetch: FetchJson = http_get_json,
    webhook_url: Optional[str] = None, post: PostFn = http_post_json, webhook_secret: Optional[str] = None,
) -> dict[str, int]:
    """Rättar PENDING h2h-spel mot ESPN. Skickar action:'GRADE' till Sheets för varje graderat spel
    om webhook_url anges (annars bara lokal databasuppdatering, t.ex. för offline-körning/tester)."""
    now = now or datetime.now(timezone.utc)
    pending = db.get_matches_by_status("PENDING")
    counts = {"graded": 0, "ungradeable_market": 0, "not_found": 0}

    ids_by_espn_sport: dict[str, set[str]] = {}
    for bet in pending:
        if bet["market"] != "h2h":
            continue
        if bet["sport"] == "nba":
            ids_by_espn_sport.setdefault("nba", set()).add(bet["match_id"])
        else:
            ids_by_espn_sport.setdefault("atp", set()).add(bet["match_id"])
            ids_by_espn_sport.setdefault("wta", set()).add(bet["match_id"])

    comps: dict[str, dict] = {}
    for espn_sport, ids in ids_by_espn_sport.items():
        comps.update(_scan_completed_competitions(espn_sport, ids, now, fetch=fetch))

    for bet in pending:
        if bet["market"] != "h2h":
            counts["ungradeable_market"] += 1
            continue
        comp = comps.get(bet["match_id"])
        if comp is None:
            counts["not_found"] += 1
            continue
        outcome = (_grade_tennis_competition(comp, bet["selection"], bet["odds"], bet["stake_sek"])
                  if bet["sport"] != "nba" else
                  _grade_h2h_winner(comp, bet["selection"], bet["odds"], bet["stake_sek"]))
        updated = db.update_match_result(bet["match_id"], bet["market"], bet["selection"],
                                         outcome.status, outcome.profit_sek)
        if not updated:
            # Kan i princip inte hända (raden kom precis från get_matches_by_status("PENDING")),
            # men räkna den inte som graderad om UPDATE av någon anledning inte träffade en rad.
            log.warning("update_match_result träffade ingen rad för %s/%s/%s - hoppar över.",
                       bet["match_id"], bet["market"], bet["selection"])
            counts["not_found"] += 1
            continue
        counts["graded"] += 1
        if outcome.note:
            log.info("Spel %s graderat %s: %s", bet["match_id"], outcome.status, outcome.note)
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
    return counts
