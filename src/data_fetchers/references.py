"""Skarpa referenspriser (KONSENSUSMOTORN fas A, 2026-12-01) - Pinnacle, DraftKings (via ESPN) och Smarkets.

Alla gratis, ingen inloggning. Varje källa ger RefQuote:s i samma form som våra Kambi-linjer
(market h2h/spreads/totals/x12, side a/b eller home/draw/away eller over/under, line), med källans egen
marginal bortrensad PER marknad och linje (fair_prob). Ingen källa gissar en saknad sida - en halv
marknad hoppas över.

VERIFIERAT 2026-12-01:
  * DraftKings via ESPN scoreboard (competitions[0].odds[0], provider id 100 "DraftKings"): NBA, NHL och
    fotboll har moneyline (home/away[/draw]), pointSpread och total med "open" och "close" (close = senaste
    pris före start). Amerikanska odds som strängar ("-161", "+136"), linjer "o238.5"/"u238.5", "-3.5".
  * Smarkets (api.smarkets.com/v3, öppet): börs, pris = mitten av bästa köp/sälj i baspunkter, bara om
    skillnaden <= 4 procentenheter (samma regel som propsboten). Fotboll + tennis.
  * Pinnacle gäst-API (guest.api.arcadia.pinnacle.com/0.1): Cloudflare BLOCKERAR svenska adresser (403 även
    för pinnacle.com) - fungerar från GitHub Actions (USA), där propsboten körde. Kräver Pinnacles PUBLIKA
    gästnyckel (den pinnacle.com själv skickar) i miljövariabeln PINNACLE_GUEST_KEY - aldrig i koden, repot
    är publikt. Två anrop per sport: /sports/{id}/matchups + /sports/{id}/markets/straight (propsbotens
    beprövade väg). Amerikanska odds; moneyline/spread/total med designation home/away/draw/over/under.
Devig: multiplikativ för tvåvägsmarknader; potensmetoden för trevägs (1X2), som i propsboten.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import requests

from src.utils.math_utils import devig_multiplicative

log = logging.getLogger(__name__)

PIN_BASE = "https://guest.api.arcadia.pinnacle.com/0.1"
PIN_SPORTS = {"nba": 4, "nhl": 19, "soccer": 29, "tennis": 33}
SMK_BASE = "https://api.smarkets.com/v3"
SMK_TYPES = {"soccer": "football_match", "tennis": "tennis_match"}
SMK_SPREAD_MAX = 400          # baspunkter (4 procentenheter)
SMK_MAX_EVENTS = 60           # Smarkets-matcher per körning (3 anrop/match, 0.5 s takt - propsboten: 80)
ESPN_SB = "https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard?dates={ymd}&limit=1000"
# soccer/all = ESPN:s samlade tavla (verifierat 2026-12-01: 80-90 matcher/dag med DraftKings-odds, större ligor)
ESPN_PATHS = {"nba": "basketball/nba", "nhl": "hockey/nhl", "soccer": "soccer/all"}

Getter = Optional[Callable[[str, dict, dict], Optional[object]]]     # (url, params, headers) -> JSON eller None


@dataclass(frozen=True)
class RefQuote:
    source: str                       # pinnacle / draftkings / smarkets
    sport: str
    home: str
    away: str
    start: datetime
    market: str                       # h2h / spreads / totals / x12
    side: str                         # home/away (h2h, spreads), draw (x12), over/under (totals)
    line: Optional[float]             # spreads: sidans egen linje; totals: totalen; annars None
    odds: float                       # decimalodds
    fair_prob: float                  # källans deviggade sannolikhet för sidan
    is_main: bool = True
    open_odds: Optional[float] = None
    open_fair: Optional[float] = None
    limit: Optional[float] = None     # Pinnacles insatstak (likviditet) om känt
    ref_id: str = ""                  # källans eget match-id
    extra: dict = field(default_factory=dict, compare=False)


def american_to_decimal(v) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip().upper()
    if s in ("EVEN", "EV", "PK"):
        return 2.0
    try:
        a = float(s.replace("+", ""))
    except ValueError:
        return None
    if a == 0:
        return None
    return 1 + a / 100.0 if a > 0 else 1 + 100.0 / abs(a)


def devig_power(odds: list[float], iters: int = 60) -> list[float]:
    """Potensmetoden: p_i = (1/o_i)^k med k så att summan blir 1 (tar mer marginal från långskott)."""
    inv = [1.0 / o for o in odds]
    lo, hi = 0.5, 3.0
    for _ in range(iters):
        k = (lo + hi) / 2
        s = sum(x ** k for x in inv)
        lo, hi = (k, hi) if s > 1 else (lo, k)
    k = (lo + hi) / 2
    ps = [x ** k for x in inv]
    t = sum(ps)
    return [p / t for p in ps]


def _ts(raw) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- Pinnacle
def _pin_league_ok(sport: str, name: str) -> bool:
    n = name.lower()
    if sport == "nba":
        return n == "nba"
    if sport == "nhl":
        return n == "nhl"
    if sport == "tennis":
        return n.startswith(("atp ", "wta ")) and not any(x in n for x in ("doubles", "challenger", "itf", "mixed"))
    return not any(x in n for x in ("corners", "bookings", "cards", "specials", "women", "u21", "u19", "u23", "esports"))


def parse_pinnacle(sport: str, matchups: list, markets: list) -> list[RefQuote]:
    """Matcher (bara huvudmatchups, inte props/special) + raka marknader för hela matchen (period 0)."""
    games: dict[int, tuple[str, str, datetime, str]] = {}
    for m in matchups or []:
        if not isinstance(m, dict) or m.get("type") != "matchup" or m.get("parent"):
            continue
        lg = (m.get("league") or {}).get("name") or ""
        if not _pin_league_ok(sport, lg):
            continue
        parts = {p.get("alignment"): p.get("name") for p in m.get("participants") or [] if isinstance(p, dict)}
        st = _ts(m.get("startTime"))
        if "home" in parts and "away" in parts and st is not None and m.get("id") is not None:
            games[m["id"]] = (parts["home"], parts["away"], st, lg)
    out: list[RefQuote] = []
    for mk in markets or []:
        if not isinstance(mk, dict) or mk.get("period", 0) != 0 or mk.get("status", "open") != "open":
            continue
        g = games.get(mk.get("matchupId"))
        if g is None:
            continue
        home, away, st, lg = g
        prices = {p.get("designation"): p for p in mk.get("prices") or [] if isinstance(p, dict)}
        lim = max((x.get("amount") or 0 for x in mk.get("limits") or [] if isinstance(x, dict)), default=None)
        main = not mk.get("isAlternate")
        typ = mk.get("type")
        base = dict(source="pinnacle", sport=sport, home=home, away=away, start=st, is_main=main, limit=lim,
                    ref_id=str(mk.get("matchupId")), extra={"league": lg})
        try:
            if typ == "moneyline":
                if "draw" in prices:
                    sides = ("home", "draw", "away")
                    odds = [american_to_decimal(prices[s].get("price")) if s in prices else None for s in sides]
                    if all(odds):
                        for s, o, p in zip(sides, odds, devig_power(odds)):
                            out.append(RefQuote(market="x12", side=s, line=None, odds=o, fair_prob=p, **base))
                else:
                    odds = [american_to_decimal(prices[s].get("price")) if s in prices else None for s in ("home", "away")]
                    if all(odds):
                        for s, o, p in zip(("home", "away"), odds, devig_multiplicative(odds)):
                            out.append(RefQuote(market="h2h", side=s, line=None, odds=o, fair_prob=p, **base))
            elif typ in ("spread", "total"):
                a, b = ("home", "away") if typ == "spread" else ("over", "under")
                if a not in prices or b not in prices:
                    continue
                odds = [american_to_decimal(prices[a].get("price")), american_to_decimal(prices[b].get("price"))]
                if not all(odds):
                    continue
                for s, o, p in zip((a, b), odds, devig_multiplicative(odds)):
                    pts = prices[s].get("points")
                    if pts is None:
                        continue
                    out.append(RefQuote(market="spreads" if typ == "spread" else "totals", side=s, line=float(pts),
                                        odds=o, fair_prob=p, **base))
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    return out


def fetch_pinnacle(sport: str, key: Optional[str] = None, get: Optional[Getter] = None) -> Optional[list[RefQuote]]:
    """None = Pinnacle kunde inte nås (saknad nyckel, blockering) - skilt från en tom lista."""
    key = key or os.environ.get("PINNACLE_GUEST_KEY")
    get = get or paced_json
    if not key or sport not in PIN_SPORTS:
        return None
    h = {"X-API-Key": key, "Referer": "https://www.pinnacle.com/", "Origin": "https://www.pinnacle.com"}
    sid = PIN_SPORTS[sport]
    mus = get(f"{PIN_BASE}/sports/{sid}/matchups", {}, h)
    mks = get(f"{PIN_BASE}/sports/{sid}/markets/straight", {"primaryOnly": "false"}, h)
    if not isinstance(mus, list) or not isinstance(mks, list):
        return None
    return parse_pinnacle(sport, mus, mks)


# ---------------------------------------------------------------- DraftKings via ESPN
def _num_line(s) -> Optional[float]:
    m = re.search(r"[+-]?\d+(?:\.\d+)?", str(s or ""))
    return float(m.group(0)) if m else None


def _now(side: Optional[dict]) -> dict:
    side = side or {}
    return side.get("current") or side.get("close") or {}


def parse_espn_dk(sport: str, scoreboard: dict) -> list[RefQuote]:
    out: list[RefQuote] = []
    for ev in (scoreboard or {}).get("events") or []:
        if not isinstance(ev, dict):
            continue
        comp = (ev.get("competitions") or [{}])[0] or {}
        odds = next((o for o in comp.get("odds") or [] if isinstance(o, dict)
                     and (o.get("provider") or {}).get("id") == "100"), None)
        cs = {c.get("homeAway"): c for c in comp.get("competitors") or [] if isinstance(c, dict)}
        st = _ts(comp.get("date") or ev.get("date"))
        if odds is None or "home" not in cs or "away" not in cs or st is None:
            continue
        home, away = cs["home"]["team"]["displayName"], cs["away"]["team"]["displayName"]
        base = dict(source="draftkings", sport=sport, home=home, away=away, start=st, ref_id=str(ev.get("id")))

        def pair(sides, getter, market, line_of=None):
            # "current" = DraftKings pris just nu; "close" kan ligga efter (verifierat 2026-12-01: +135 mot +145).
            o_now = [american_to_decimal(getter(s, "current") or getter(s, "close")) for s in sides]
            o_open = [american_to_decimal(getter(s, "open")) for s in sides]
            if not all(o and o > 1 for o in o_now):
                return
            dv = devig_power if len(sides) == 3 else devig_multiplicative
            fair = dv(o_now)
            fair_open = dv(o_open) if all(o and o > 1 for o in o_open) else [None] * len(sides)
            for s, o, p, oo, po in zip(sides, o_now, fair, o_open, fair_open):
                out.append(RefQuote(market=market, side=s, line=line_of(s) if line_of else None, odds=o, fair_prob=p,
                                    open_odds=oo, open_fair=po, **base))
        ml = odds.get("moneyline") or {}
        g = lambda s, when: ((ml.get(s) or {}).get(when) or {}).get("odds")      # "current" saknas -> "close" (o_now)
        if "draw" in ml:
            pair(("home", "draw", "away"), g, "x12")
        else:
            pair(("home", "away"), g, "h2h")
        ps = odds.get("pointSpread") or {}
        if ps.get("home") and ps.get("away"):
            line = lambda s: _num_line(_now(ps.get(s)).get("line"))
            if line("home") is not None and line("away") is not None and abs(line("home") + line("away")) < 1e-9:
                pair(("home", "away"), lambda s, w: (_now(ps.get(s)) if w != "open" else (ps.get(s) or {}).get("open") or {}).get("odds"),
                     "spreads", line)
        tot = odds.get("total") or {}
        if tot.get("over") and tot.get("under"):
            line = lambda s: _num_line(_now(tot.get(s)).get("line"))
            if line("over") is not None and line("over") == line("under"):
                pair(("over", "under"), lambda s, w: (_now(tot.get(s)) if w != "open" else (tot.get(s) or {}).get("open") or {}).get("odds"),
                     "totals", line)
    return out


def fetch_espn_dk(sport: str, now: datetime, days: int = 2, get: Optional[Getter] = None) -> list[RefQuote]:
    path = ESPN_PATHS.get(sport)
    if not path:
        return []
    get = get or paced_json
    out: list[RefQuote] = []
    seen: set = set()
    for k in range(-1, days):
        ymd = (now + timedelta(days=k)).strftime("%Y%m%d")
        sb = get(ESPN_SB.format(path=path, ymd=ymd), {}, {})
        for q in parse_espn_dk(sport, sb if isinstance(sb, dict) else {}):
            key = (q.ref_id, q.market, q.side)
            if key not in seen and q.start > now:
                seen.add(key)
                out.append(q)
    return out


# ---------------------------------------------------------------- Smarkets
SMK_WINNER = {"Full-time result": "x12", "Match winner": "h2h", "Winner": "h2h"}


@dataclass(frozen=True)
class SmkEvent:
    id: str
    home: str
    away: str
    start: datetime


def smarkets_events(sport: str, now: datetime, hours: float = 36.0, get: Getter = None,
                    max_pages: int = 10) -> list[SmkEvent]:
    """Kommande matcher (singel - dubbel i tennis har '/' i namnet och tas bort)."""
    get = get or paced_json
    typ = SMK_TYPES.get(sport)
    if not typ:
        return []
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    url, params = f"{SMK_BASE}/events/", {"type": typ, "state": "upcoming", "limit": 200,
                                          "start_datetime_min": now.strftime(fmt),
                                          "start_datetime_max": (now + timedelta(hours=hours)).strftime(fmt)}
    out: list[SmkEvent] = []
    for _ in range(max_pages):
        raw = get(url, params, {}) or {}
        evs = raw.get("events") or [] if isinstance(raw, dict) else []
        for e in evs:
            name = e.get("name") or ""
            st = _ts(e.get("start_datetime"))
            if " vs " in name and "/" not in name and st is not None:
                h, a = [x.strip() for x in name.split(" vs ", 1)]
                out.append(SmkEvent(str(e["id"]), h, a, st))
        nxt = (raw.get("pagination") or {}).get("next_page") if isinstance(raw, dict) else None
        if not evs or not nxt:
            break
        url, params = f"{SMK_BASE}/events/{nxt}", {}
    return out


def smarkets_quotes(sport: str, ev: SmkEvent, get: Getter = None) -> list[RefQuote]:
    """Matchvinnare/1X2 och (fotboll) Över/under X.5 för EN match - mittpris, hela marknaden måste ha priser."""
    get = get or paced_json
    mk = (get(f"{SMK_BASE}/events/{ev.id}/markets/", {}, {}) or {}).get("markets") or []
    want: dict[str, str] = {}
    for m in mk:
        n = (m.get("name") or "").strip()
        if n in SMK_WINNER:
            want[str(m["id"])] = SMK_WINNER[n]
        elif sport == "soccer" and re.fullmatch(r"Over/under \d+\.5", n):
            want[str(m["id"])] = "totals"
    if not want:
        return []
    ids = ",".join(want)
    cons = (get(f"{SMK_BASE}/markets/{ids}/contracts/", {}, {}) or {}).get("contracts") or []
    quotes = get(f"{SMK_BASE}/markets/{ids}/quotes/", {}, {}) or {}
    if not cons or not isinstance(quotes, dict):
        return []
    by_market: dict[str, list] = {}
    for c in cons:
        q = quotes.get(str(c.get("id"))) or {}
        bids, offers = q.get("bids") or [], q.get("offers") or []
        mid = str(c.get("market_id"))
        if not bids or not offers:
            by_market.setdefault(mid, []).append(None)
            continue
        b, o = max(x["price"] for x in bids), min(x["price"] for x in offers)
        by_market.setdefault(mid, []).append(None if (o - b > SMK_SPREAD_MAX or o <= b) else (c, (b + o) / 2 / 10000))
    out: list[RefQuote] = []
    for mid, items in by_market.items():
        kind = want.get(mid)
        if kind is None or any(x is None for x in items):
            continue
        tot = sum(p for _c, p in items)
        if tot <= 0:
            continue
        base = dict(source="smarkets", sport=sport, home=ev.home, away=ev.away, start=ev.start, ref_id=ev.id)
        for c, p in items:
            slug = (c.get("slug") or "").lower()
            name = (c.get("name") or "").strip()
            side: Optional[str] = None
            line: Optional[float] = None
            if kind == "x12" and slug in ("home", "draw", "away"):
                side = slug
            elif kind == "h2h":
                side = "home" if _same_name(name, ev.home) else "away" if _same_name(name, ev.away) else None
            elif kind == "totals" and slug in ("over", "under"):
                m = _NUM.search(name)
                side, line = slug, (float(m.group(1)) if m else None)
                if line is None:
                    side = None
            if side is None:
                continue
            out.append(RefQuote(market=kind, side=side, line=line, odds=round(1 / p, 4), fair_prob=p / tot, **base))
    expected = {"x12": 3, "h2h": 2, "totals": 2}
    groups: dict[tuple, int] = {}
    for q in out:
        groups[(q.market, q.line)] = groups.get((q.market, q.line), 0) + 1
    return [q for q in out if groups[(q.market, q.line)] == expected[q.market]]


_NUM = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*(?:goals|games)?\s*$", re.I)


def _same_name(a: str, b: str) -> bool:
    from rapidfuzz import fuzz
    return fuzz.token_sort_ratio(_norm(a), _norm(b)) >= 88


# ---------------------------------------------------------------- matchning mot våra matcher
@lru_cache(maxsize=50000)
def _norm(s: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s).strip()


@lru_cache(maxsize=50000)
def _tennis_parts(name: str) -> tuple[str, Optional[str]]:
    """(efternamn, förnamnets initial) ur 'Jannik Sinner', 'Sinner J', 'J. Sinner', 'De Minaur A'.
    Efternamn = sista ordet med fler än en bokstav; initial = ett ensamt tecken, annars första ordets
    första bokstav när namnet har flera ord."""
    toks = [t for t in _norm(name).split() if t]
    long_toks = [t for t in toks if len(t) > 1]
    if not long_toks:
        return (toks[0] if toks else ""), None
    single = [t for t in toks if len(t) == 1]
    if single:
        return long_toks[-1], single[0]
    return long_toks[-1], (toks[0][0] if len(toks) > 1 else None)


_TEAM_NOISE = ("fc", "cf", "afc", "sc", "ac", "ssc", "as", "tsg", "vfb", "vfl", "rb", "bk", "if", "ff", "fk", "sk",
               "the", "club", "calcio", "cd", "ud", "sd", "ca", "1899", "1900", "1904", "1909", "04", "05")
_TEAM_MARKER_WORDS = {"women", "w", "ii", "b", "reserve", "reserves", "youth", "academy", "olympic"}


@lru_cache(maxsize=50000)
def _team_markers(name: str) -> frozenset[str]:
    """Ungdoms-/dam-/B-lagsmarkörer som ord: 'u21', 'u 21', 'women', 'ii', 'b' ..."""
    toks = _norm(name).split()
    out = {t for t in toks if t in _TEAM_MARKER_WORDS}
    for i, t in enumerate(toks):
        age = None
        if t.startswith("u") and t[1:].isdigit():
            age = t[1:]
        elif t == "u" and i + 1 < len(toks) and toks[i + 1].isdigit():
            age = toks[i + 1]
        if age is not None and 15 <= int(age) <= 23:
            out.add("u" + str(int(age)))
    return frozenset(out)


@lru_cache(maxsize=50000)
def team_key(name: str) -> str:
    return " ".join(t for t in _norm(name).split() if t not in _TEAM_NOISE)


def name_score(a: str, b: str, sport: str) -> float:
    from rapidfuzz import fuzz
    if sport == "soccer":
        # Ungdoms-, dam- och B-lag får aldrig blandas ihop med A-laget, hur lika namnen än är.
        if _team_markers(a) != _team_markers(b):
            return 0.0
        ka, kb = team_key(a), team_key(b)
        return max(fuzz.ratio(ka, kb), fuzz.token_sort_ratio(ka, kb))
    if sport == "tennis":
        (sa, ia), (sb, ib) = _tennis_parts(a), _tennis_parts(b)
        if ia and ib and ia != ib:
            return 0.0              # Stefanos/Petros Tsitsipas: samma efternamn, olika spelare
        return fuzz.ratio(sa, sb)
    return fuzz.token_sort_ratio(_norm(a), _norm(b))


START_TOL_H = {"tennis": 8.0, "soccer": 2.0}
MIN_NAME_SCORE = {"soccer": 80.0}       # lagnamn skrivs olika mellan bolagen; 88 gäller spelarnamn (CLAUDE.md)


def match_side_map(sport: str, name_a: str, name_b: str, start: Optional[datetime],
                   ref_home: str, ref_away: str, ref_start: datetime) -> Optional[dict[str, str]]:
    """{'home': 'a'|'b', 'away': 'a'|'b'} om referensmatchen är VÅR match, annars None.
    Båda namnen måste träffa (>= 88) och starttiden ligga inom toleransen (3 h, tennis 8 h)."""
    if start is not None and abs((ref_start - start).total_seconds()) > START_TOL_H.get(sport, 3.0) * 3600:
        return None
    straight = min(name_score(name_a, ref_home, sport), name_score(name_b, ref_away, sport))
    swapped = min(name_score(name_a, ref_away, sport), name_score(name_b, ref_home, sport))
    if max(straight, swapped) < MIN_NAME_SCORE.get(sport, 88.0) or straight == swapped:
        return None
    return {"home": "a", "away": "b"} if straight > swapped else {"home": "b", "away": "a"}


def quotes_for_match(quotes: list[RefQuote], sport: str, name_a: str, name_b: str,
                     start: Optional[datetime], espn_id: Optional[str] = None) -> list[RefQuote]:
    """Källans citat för vår match, översatta till våra sidor: h2h/spreads 'a'/'b', totals over/under,
    x12 'a'/'draw'/'b'. Exakt EN referensmatch per källa, annars inget (aldrig en gissning)."""
    by_ref: dict[tuple[str, str], list[RefQuote]] = {}
    for q in quotes:
        by_ref.setdefault((q.source, q.ref_id), []).append(q)
    hits: dict[str, list[tuple[dict, list[RefQuote]]]] = {}
    for (src, rid), qs in by_ref.items():
        q0 = qs[0]
        if espn_id is not None and src == "draftkings":
            if rid != str(espn_id):
                continue
            sm = {"home": "a", "away": "b"} if q0.sport in ("nba", "nhl") else None
            sm = sm or match_side_map(sport, name_a, name_b, start, q0.home, q0.away, q0.start)
        else:
            sm = match_side_map(sport, name_a, name_b, start, q0.home, q0.away, q0.start)
        if sm is not None:
            hits.setdefault(src, []).append((sm, qs))
    out: list[RefQuote] = []
    for src, found in hits.items():
        if len(found) != 1:
            log.warning("Referens %s: %d träffar för %s - %s, används inte.", src, len(found), name_a, name_b)
            continue
        sm, qs = found[0]
        for q in qs:
            side = sm.get(q.side, q.side)        # home/away -> a/b; draw/over/under oförändrade
            out.append(RefQuote(**{**q.__dict__, "side": side}))
    return out


class RefBook:
    """Hämtar varje källa högst en gång per körning och sport (Smarkets: marknader bara för matcher vi frågar
    efter). Fel i en källa påverkar aldrig de andra - källan saknas bara."""

    def __init__(self, now: datetime, get: Getter = None, pinnacle_key: Optional[str] = None):
        self.now, self.get = now, get or paced_json
        self.key = pinnacle_key if pinnacle_key is not None else os.environ.get("PINNACLE_GUEST_KEY")
        self._bulk: dict[str, list[RefQuote]] = {}
        self._smk_events: dict[str, list[SmkEvent]] = {}
        self._smk_quotes: dict[tuple[str, str], list[RefQuote]] = {}
        self.status: dict[str, str] = {}

    def _load(self, sport: str) -> list[RefQuote]:
        if sport not in self._bulk:
            qs: list[RefQuote] = []
            try:
                pin = fetch_pinnacle(sport, self.key, self.get) if self.key else None
                self.status[f"pinnacle/{sport}"] = "saknar nyckel" if not self.key else ("ej nåbar" if pin is None else f"{len(pin)} citat")
                qs += pin or []
            except Exception:
                log.exception("Pinnacle %s kunde inte läsas.", sport)
            try:
                dk = fetch_espn_dk(sport, self.now, get=self.get) if sport in ESPN_PATHS else []
                if sport in ESPN_PATHS:
                    self.status[f"draftkings/{sport}"] = f"{len(dk)} citat"
                qs += dk
            except Exception:
                log.exception("DraftKings %s kunde inte läsas.", sport)
            self._bulk[sport] = qs
        return self._bulk[sport]

    def for_match(self, sport: str, name_a: str, name_b: str, start: Optional[datetime],
                  espn_id: Optional[str] = None) -> list[RefQuote]:
        out = quotes_for_match(self._load(sport), sport, name_a, name_b, start, espn_id)
        if sport in SMK_TYPES:
            try:
                if sport not in self._smk_events:
                    self._smk_events[sport] = smarkets_events(sport, self.now, get=self.get)
                    self.status[f"smarkets/{sport}"] = f"{len(self._smk_events[sport])} matcher"
                evs = [e for e in self._smk_events[sport]
                       if match_side_map(sport, name_a, name_b, start, e.home, e.away, e.start)]
                key = (sport, evs[0].id) if len(evs) == 1 else None
                n_sport = sum(1 for k in self._smk_quotes if k[0] == sport)     # taket gäller per sport
                if key is not None and (key in self._smk_quotes or n_sport < SMK_MAX_EVENTS):
                    if key not in self._smk_quotes:
                        self._smk_quotes[key] = smarkets_quotes(sport, evs[0], self.get)
                    out += quotes_for_match(self._smk_quotes[key], sport, name_a, name_b, start)
            except Exception:
                log.exception("Smarkets %s kunde inte läsas.", sport)
        return out


# ---------------------------------------------------------------- takt (Smarkets svarar 429 vid täta anrop)
_LAST_CALL: dict[str, float] = {}
# Brytare: en värd som fortsätter svara 429 efter omförsöken stängs av resten av körningen (från GitHubs
# delade adresser kan Smarkets strypa hårt - varje anrop kostade då ~9 s väntan).
_BLOCKED: set[str] = set()
CALL_SECONDS: dict[str, float] = {}
MIN_INTERVAL = {"api.smarkets.com": 0.5}


def paced_json(url: str, params: Optional[dict] = None, headers: Optional[dict] = None) -> Optional[object]:
    import time
    host = url.split("/")[2]
    if host in _BLOCKED:
        return None
    t_start = time.time()
    try:
        return _paced_once(url, host, params, headers)
    finally:
        CALL_SECONDS[host] = CALL_SECONDS.get(host, 0.0) + time.time() - t_start


def _paced_once(url: str, host: str, params: Optional[dict], headers: Optional[dict]) -> Optional[object]:
    import time
    for attempt in range(3):
        wait = MIN_INTERVAL.get(host, 0.0) - (time.time() - _LAST_CALL.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)
        _LAST_CALL[host] = time.time()
        try:
            r = requests.get(url, params=params or {}, headers={"User-Agent": "Mozilla/5.0", **(headers or {})},
                             timeout=25)
        except requests.RequestException as ex:
            log.warning("Referens %s: %s", url.split("?")[0], ex)
            return None
        if r.status_code == 429 and attempt < 2:
            time.sleep(3.0 * (attempt + 1))
            continue
        if r.status_code == 429:
            _BLOCKED.add(host)
            log.warning("Referens %s: strypt (429) - avstängd resten av körningen.", host)
            return None
        if r.status_code != 200:
            log.warning("Referens %s: HTTP %s", url.split("?")[0], r.status_code)
            return None
        try:
            return r.json()
        except ValueError:
            return None
    return None
