"""Rättning av fotbollsspel (konsensusmotorn fas C, 2026-12-01).

Fotbollsspelen har Kambis match-id ('k<id>'), inte ESPN:s - matchen letas därför upp på ESPN:s samlade
fotbollstavla (soccer/all/scoreboard, ~90 matcher/dag i större ligor) på lagnamn (references.match_side_map,
samma regler som kopplingen till referenserna) och avspark inom 3 h. ESPN sorterar på amerikanskt datum:
både UTC-dagen och dagen fem timmar tidigare provas (propsbotens erfarenhet).

Alla marknader gäller 90 minuter + tillägg. Gick matchen till förlängning/straffar (STATUS_FINAL_OT/
_AET/_PEN) läses 90-minutersresultatet ur summary: summan av de två första periodernas mål (verifierat
live 2026-12-01: linescores = [1:a halvlek, 2:a halvlek, förl. 1, förl. 2, straffar]). Saknas det -> ingen
rättning (aldrig gissat).

Asiatiska linjer: hel linje exakt = VOID (insatsen tillbaka); kvartslinje = halva insatsen på var
närliggande linje -> halv vinst (WON, halva vinsten) eller halv förlust (LOST, halva insatsen).
En match som inte hittas inom 14 dygn lämnas öppen (logg) - ingen rättning på gissning.

Reservkälla (2026-12-06): ESPN saknar mindre ligor (t.ex. Liga Portugal 2: Tondela - Penafiel hittades
inte). Hittas matchen inte (eller saknar slutresultat) på ESPN slås den upp på TheSportsDB:s
sök-API (`TsdbSoccer`, publika testnyckeln 123, ~30 anrop/min). Samma namn-/starttidskoppling som ESPN
(references.match_side_map, exakt EN träff) och bara status FT: förlängning/straffar (AET/PEN) ger inget
90-minutersresultat där -> ingen rättning. Manuell rättning vid behov: src/manual_grade.py.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from urllib.parse import quote
from datetime import datetime, timedelta, timezone
from typing import Optional

from src.database.db_manager import DatabaseManager, parse_utc
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer/all"
AFTER_START = timedelta(hours=2, minutes=30)
GIVE_UP = timedelta(days=14)
TSDB = "https://www.thesportsdb.com/api/v1/json/123"
_CLUB_WORDS = {"cd", "de", "da", "do", "fc", "sc", "cf", "ac", "as", "afc", "ud", "sd", "fk", "sk", "nk", "bk", "if", "il",
               "the", "sv", "ssc", "rc", "cs", "sp", "us", "ca", "fcv"}
EXTRA_TIME = ("STATUS_FINAL_OT", "STATUS_FINAL_2OT", "STATUS_FINAL_AET", "STATUS_FINAL_PEN", "STATUS_FINAL_ET")


def parts(line: float) -> list[float]:
    """Kvartslinje -> två halvor (2.25 -> 2.0 och 2.5); annars linjen själv."""
    q = round(line * 4)
    return [(q - 1) / 4, (q + 1) / 4] if q % 2 else [line]


def settle(market: str, side: str, line: Optional[float], home: int, away: int, odds: float,
           stake: float) -> tuple[str, float]:
    """(status, resultat i kr). side: a = hemma, b = borta, draw, over, under."""
    if market == "x12":
        won = {"a": home > away, "draw": home == away, "b": away > home}[side]
        return ("WON", round((odds - 1) * stake, 2)) if won else ("LOST", -stake)
    res = 0.0
    ps = parts(float(line))
    for ln in ps:
        if market == "totals":
            m = (home + away - ln) if side == "over" else (ln - home - away)
        else:
            m = (home + ln - away) if side == "a" else (away + ln - home)
        part = stake / len(ps)
        res += (odds - 1) * part if m > 1e-9 else 0.0 if abs(m) <= 1e-9 else -part
    res = round(res, 2)
    return ("WON" if res > 0 else "LOST" if res < 0 else "VOID"), res


def _side_of(row: dict) -> Optional[str]:
    home, away = _teams(row)
    pick = row.get("pick")
    if row["market"] == "totals":
        return "over" if pick == "Over" else "under" if pick == "Under" else None
    if row["market"] == "x12" and pick == "Oavgjort":
        return "draw"
    return "a" if pick == home else "b" if pick == away else None


def _teams(row: dict) -> tuple[str, str]:
    name = row.get("match_name") or ""
    h, _, a = name.partition(" – ")
    return h.strip(), a.strip()


class EspnSoccer:
    def __init__(self, fetch: FetchJson = http_get_json):
        self.fetch = fetch
        self._days: dict[str, list] = {}

    def _events(self, day: str) -> list:
        if day not in self._days:
            raw = self.fetch(f"{BASE}/scoreboard?dates={day}&limit=1000") or {}
            self._days[day] = raw.get("events") or [] if isinstance(raw, dict) else []
        return self._days[day]

    def find(self, home: str, away: str, start: datetime) -> Optional[dict]:
        from src.data_fetchers.references import match_side_map
        days = dict.fromkeys(t.strftime("%Y%m%d") for t in (start, start - timedelta(hours=5)))
        hits = []
        for day in days:
            for ev in self._events(day):
                comp = (ev.get("competitions") or [{}])[0]
                cs = {c.get("homeAway"): (c.get("team") or {}).get("displayName") or "" for c in comp.get("competitors") or []}
                try:
                    st = datetime.fromisoformat(str(ev.get("date")).replace("Z", "+00:00"))
                except ValueError:
                    continue
                sm = match_side_map("soccer", home, away, start, cs.get("home", ""), cs.get("away", ""), st)
                if sm == {"home": "a", "away": "b"} and ev not in hits:
                    hits.append(ev)
        return hits[0] if len(hits) == 1 else None

    def score_90(self, ev: dict) -> Optional[tuple[int, int]]:
        st = (ev.get("status") or {}).get("type") or {}
        if not st.get("completed"):
            return None
        comp = (ev.get("competitions") or [{}])[0]
        if (st.get("name") or "").upper() in EXTRA_TIME:
            raw = self.fetch(f"{BASE}/summary?event={ev.get('id')}") or {}
            comp = (((raw.get("header") or {}).get("competitions")) or [{}])[0] if isinstance(raw, dict) else {}
            got = {}
            for c in comp.get("competitors") or []:
                ls = c.get("linescores") or []
                if len(ls) < 2:
                    return None
                try:
                    got[c.get("homeAway")] = int(float(ls[0].get("displayValue"))) + int(float(ls[1].get("displayValue")))
                except (TypeError, ValueError):
                    return None
            return (got["home"], got["away"]) if len(got) == 2 else None
        sc = {c.get("homeAway"): c.get("score") for c in comp.get("competitors") or []}
        try:
            return int(float(sc["home"])), int(float(sc["away"]))
        except (KeyError, TypeError, ValueError):
            return None


def _name_variants(name: str) -> list[str]:
    """Sökvarianter för ett lagnamn: som det står, utan klubbprefix (CD de Tondela -> Tondela)."""
    base = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9 ]", " ", base).split()
    core = [w for w in base if w.lower() not in _CLUB_WORDS] or base
    return list(dict.fromkeys([" ".join(base), " ".join(core)]))


class TsdbSoccer:
    """Reservkälla för slutresultat (mindre ligor som ESPN saknar). Enbart status FT godtas."""

    def __init__(self, fetch: FetchJson = http_get_json):
        self.fetch = fetch

    def score_90(self, home: str, away: str, start: datetime) -> Optional[tuple[int, int]]:
        from src.data_fetchers.references import match_side_map
        queries = []
        for h in _name_variants(home):
            for a in _name_variants(away):
                queries.append(f"{h}_vs_{a}".replace(" ", "_"))
        hits = {}
        for q in dict.fromkeys(queries):
            raw = self.fetch(f"{TSDB}/searchevents.php?e={quote(q)}") or {}
            for ev in (raw.get("event") or []) if isinstance(raw, dict) else []:
                try:
                    st = datetime.fromisoformat(str(ev.get("strTimestamp"))).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                sm = match_side_map("soccer", home, away, start, ev.get("strHomeTeam") or "", ev.get("strAwayTeam") or "", st)
                if sm is not None:
                    hits[ev.get("idEvent")] = (sm, ev)
            if hits:
                break
        if len(hits) != 1:
            return None
        sm, ev = next(iter(hits.values()))
        if (ev.get("strStatus") or "").upper() != "FT" or (ev.get("strPostponed") or "no").lower() == "yes":
            return None
        try:
            h, a = int(ev["intHomeScore"]), int(ev["intAwayScore"])
        except (KeyError, TypeError, ValueError):
            return None
        return (h, a) if sm["home"] == "a" else (a, h)


def grade_soccer(db: DatabaseManager, now: Optional[datetime] = None, fetch: FetchJson = http_get_json,
                 webhook_url: Optional[str] = None, webhook_secret: Optional[str] = None) -> dict[str, int]:
    """Rättar PENDING/SHADOW och (hypotetiskt) EXPIRED/WITHDRAWN fotbollsspel. Riktiga spel: Sheets-
    uppdatering och resultatbesked som övriga sporter."""
    now = now or datetime.now(timezone.utc)
    espn = EspnSoccer(fetch)
    espn.tsdb = TsdbSoccer(fetch)
    counts = {"graded": 0, "graded_shadow": 0, "graded_untaken": 0, "not_found": 0, "waiting": 0}
    rows = [r for r in db.get_matches_by_status("PENDING") + db.get_matches_by_status("SHADOW") if r.get("sport") == "soccer"]
    untaken = [r for r in db.get_untaken_to_grade() if r.get("sport") == "soccer"]
    for r in rows + untaken:
        try:
            _grade_row(db, espn, r, r in untaken, now, counts, webhook_url, webhook_secret)
        except Exception:   # en trasig rad får aldrig stoppa rättningen av de andra
            log.exception("Fotbollsspel %s/%s kunde inte rättas - försöker igen nästa körning.", r["match_id"], r["market"])
    return counts


def _grade_row(db: DatabaseManager, espn: "EspnSoccer", r: dict, is_untaken: bool, now: datetime, counts: dict,
               webhook_url: Optional[str], webhook_secret: Optional[str]) -> None:
    from src.grader import _sport_totals
    from src.notifications.result_notifier import enqueue_result
    from src.sheets_sync.webhook_sender import send_grade_update
    start = parse_utc(r.get("start_time"))
    if start is None or now < start + AFTER_START or now > start + GIVE_UP:
        counts["waiting"] += 1
        return
    home, away = _teams(r)
    side = _side_of(r)
    ev = espn.find(home, away, start) if side else None
    score = espn.score_90(ev) if ev else None
    if score is None:   # ESPN saknar matchen (mindre liga) eller har inget slutresultat -> reservkälla
        score = espn.tsdb.score_90(home, away, start) if getattr(espn, "tsdb", None) else None
    if score is None or (r["market"] != "x12" and r.get("line") is None):
        counts["not_found"] += 1
        return
    status, profit = settle(r["market"], side, r.get("line"), score[0], score[1], r["odds"], r["stake_sek"])
    if is_untaken:
        counts["graded_untaken"] += db.set_hypothetical_result(r["match_id"], r["market"], r["selection"], status, profit)
        return
    if not db.update_match_result(r["match_id"], r["market"], r["selection"], status, profit):
        return
    if r.get("is_shadow"):
        counts["graded_shadow"] += 1
        return
    counts["graded"] += 1
    enqueue_result(db, r, status, profit, None, None, totals_fn=_sport_totals(db),
                   score=f"{home} {score[0]} – {score[1]} {away} (90 min)")
    if webhook_url:
        send_grade_update(r["match_id"], r["market"], r["selection"], status, profit, "soccer", webhook_url,
                          secret=webhook_secret)
