"""Kambi fotboll (konsensusmotorn fas C, 2026-12-01): matcher och huvudmarknader hos Paf/Svenska Spel/ATG.

Verifierat live 2026-12-01 (paf, listView/football/all/all/all/matches.json):
  * ~150 matcher inom 24 h, varav ~60 e-sport ("|Esports Football|" i path) - de tas bort.
  * "Full Time" (taggad MAIN) = 1X2 över 90 minuter: OT_ONE / OT_CROSS / OT_TWO.
  * "Asian Handicap" (huvudlinjen taggad MAIN_LINE): två utfall med deltagarens namn och SIDANS EGEN linje
    (x 1000), hela/halva/kvartslinjer.
  * "Total Goals" (halvlinjer) och "Asian Total" (hela/kvartslinjer): OT_OVER / OT_UNDER, linje x 1000.
  * "Handicap"/"3-Way Handicap" (europeiskt handikapp), halvlekar, lagtotaler m.m. läses inte.
Ett utfall som är avstängt (SUSPENDED/saknar odds) tar bort hela erbjudandet (en halv marknad kan inte deviggas).
Devig per bolag och linje: potensmetoden för 1X2, multiplikativ för tvåvägs - sedan bästa pris över bolagen,
sannolikheten = snittet av bolagens deviggade (samma princip som kambi_odds.find_lines).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from urllib.parse import urlencode

from src.data_fetchers.kambi_odds import BASES, MarketLine, _get
from src.data_fetchers.references import devig_power, name_score
from src.utils.math_utils import devig_multiplicative
from src.utils.net_utils import http_get_json

log = logging.getLogger(__name__)

LIST_PATH = "listView/football/all/all/all/matches.json"
OFFERINGS = ("paf", "svenskaspel")       # bolagen delar oftast pris (propsbot: två räcker, sparar anrop)
X12_LABELS = {"full time", "match odds", "1x2", "match result", "full time result"}
TOTAL_LABELS = {"total goals", "total goals - full time", "asian total", "asian total - full time"}
AH_LABELS = {"asian handicap", "asian handicap - full time"}
EXCLUDE_PATH = ("esports", "e-sports", "esoccer", "virtual", "efootball", "cyber")


@dataclass(frozen=True)
class FootballEvent:
    event_id: int
    home: str
    away: str
    start: datetime
    league: str


def _ts(raw) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def fetch_events(now: datetime, hours: float = 24.0, offering: str = "paf", fetch=http_get_json) -> list[FootballEvent]:
    raw = _get(offering, LIST_PATH, {"useCombined": "true"}, fetch) or {}
    out = []
    for it in raw.get("events") or []:
        ev = it.get("event", it) if isinstance(it, dict) else {}
        st = _ts(ev.get("start"))
        if st is None or not (now < st <= now + timedelta(hours=hours)) or ev.get("state") not in (None, "NOT_STARTED"):
            continue
        path = " / ".join(p.get("englishName") or p.get("name") or "" for p in ev.get("path") or [])
        if any(w in path.lower() for w in EXCLUDE_PATH):
            continue
        home = ev.get("homeName") or (ev.get("name") or " - ").split(" - ")[0]
        away = ev.get("awayName") or (ev.get("name") or " - ").split(" - ")[-1]
        if home and away and ev.get("id") is not None:
            out.append(FootballEvent(int(ev["id"]), home.strip(), away.strip(), st, path))
    return out


def _quarter_ok(x: float) -> bool:
    return abs(x * 4 - round(x * 4)) < 1e-9


def parse_offers(raw: dict, home: str, away: str) -> list[tuple[str, str, Optional[float], float, bool, float]]:
    """[(market, side, line, odds, is_main, fair_prob)] för ETT bolag. Sidor: x12 a/draw/b, spreads a/b
    (sidans egen linje), totals over/under."""
    out = []
    for bo in (raw or {}).get("betOffers") or []:
        lab = ((bo.get("criterion") or {}).get("englishLabel") or "").strip().lower()
        outs = bo.get("outcomes") or []
        if not outs or any(o.get("status", "OPEN") != "OPEN" or not o.get("odds") for o in outs):
            continue
        tags = set(bo.get("tags") or [])
        main = bool(tags & {"MAIN", "MAIN_LINE"})
        try:
            if lab in X12_LABELS:
                t = {o.get("type"): o["odds"] / 1000 for o in outs}
                if not all(k in t for k in ("OT_ONE", "OT_CROSS", "OT_TWO")):
                    continue
                odds = [t["OT_ONE"], t["OT_CROSS"], t["OT_TWO"]]
                for side, o, p in zip(("a", "draw", "b"), odds, devig_power(odds)):
                    out.append(("x12", side, None, o, True, p))
            elif lab in TOTAL_LABELS and len(outs) == 2:
                by = {o.get("type"): o for o in outs}
                if "OT_OVER" not in by or "OT_UNDER" not in by or by["OT_OVER"].get("line") is None:
                    continue
                ln = by["OT_OVER"]["line"] / 1000
                if by["OT_UNDER"].get("line") != by["OT_OVER"]["line"] or not _quarter_ok(ln):
                    continue
                odds = [by["OT_OVER"]["odds"] / 1000, by["OT_UNDER"]["odds"] / 1000]
                for side, o, p in zip(("over", "under"), odds, devig_multiplicative(odds)):
                    out.append(("totals", side, ln, o, main, p))
            elif lab in AH_LABELS and len(outs) == 2:
                # Sidan ur deltagarens namn (aldrig ur ordningen - fel ordning vore fel lag med fel tecken).
                sides = []
                for o in outs:
                    nm = (o.get("participant") or o.get("label") or "").strip()
                    sh, sa = name_score(nm, home, "soccer"), name_score(nm, away, "soccer")
                    sides.append("a" if nm == home or (sh >= 80 > sa) else "b" if nm == away or (sa >= 80 > sh) else None)
                if sorted(s or "" for s in sides) != ["a", "b"] or any(o.get("line") is None for o in outs):
                    continue
                lines = [o["line"] / 1000 for o in outs]
                if abs(lines[0] + lines[1]) > 1e-9 or not _quarter_ok(lines[0]):
                    continue
                odds = [o["odds"] / 1000 for o in outs]
                for side, ln, o, p in zip(sides, lines, odds, devig_multiplicative(odds)):
                    out.append(("spreads", side, ln, o, main, p))
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    return out


def fetch_lines(ev: FootballEvent, offerings: tuple[str, ...] = OFFERINGS, fetch=http_get_json) -> list[MarketLine]:
    """Alla 1X2-, AH- och totallinjer för matchen över bolagen. Tom lista = inga priser."""
    groups: dict[tuple, dict[str, tuple[float, float, bool]]] = {}
    for off in offerings:
        # Bara Kambis huvudserver: ett bolag som inte erbjuder matchen svarar 404 där, och reservservern
        # (kambicdn.org) är onåbar från GitHub - varje sådant anrop kostade 3 x 30 s (verifierat 2026-12-01).
        raw = fetch(f"{BASES[0]}/{off}/betoffer/event/{ev.event_id}.json?"
                    + urlencode({"lang": "en_GB", "market": "SE", "includeParticipants": "true"}))
        if not raw:
            continue
        for market, side, line, odds, main, p in parse_offers(raw, ev.home, ev.away):
            key = (market, side, None if line is None else round(line * 1000))
            prev = groups.setdefault(key, {}).get(off)
            if prev is None or odds > prev[0]:      # "Total Goals" och "Asian Total" på samma linje: bästa
                groups[key][off] = (odds, p, main)
    out = []
    for (market, side, lk), books in groups.items():
        best_book, (best, _p, _m) = max(books.items(), key=lambda kv: kv[1][0])
        out.append(MarketLine(market=market, side=side, line=None if lk is None else lk / 1000,
                              true_prob=sum(v[1] for v in books.values()) / len(books), best_price=best,
                              best_bookmaker=best_book, n_bookmakers=len(books),
                              is_main_line=any(v[2] for v in books.values()),
                              prices=tuple((b, v[0]) for b, v in books.items())))
    return out
