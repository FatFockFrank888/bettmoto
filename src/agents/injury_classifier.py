"""Agent 1 (FAS 1/4) - GRATIS, regelbaserad ersättning för en Anthropic API-baserad klassificerare.

BESLUT 2026-11-30 (användarens uttryckliga val, se CLAUDE.md p.3): Anthropic API kräver betald,
löpande kredit helt separat från Claude-prenumerationen för varje automatiserat anrop - oacceptabel
återkommande kostnad för det här projektet. Den här modulen ersätter den ursprungliga LLM-baserade
designen med deterministisk nyckelords-/mönstermatchning, men behåller EXAKT samma InjuryFact-
kontrakt (entity_name, sport, status, minutes_limit, fatigue_flag, impact_summary, source) så att
Fas 5 kan konsumera resultatet identiskt oavsett vilken klassificerare som används.

PRECISION FRAMFÖR TÄCKNING (NOLL-HALLUCINATION): hellre hoppa över en oklar nyhet (returnera None)
än att gissa status, spelarnamn eller sport ur fritext vi inte kan tolka säkert.
  - ESPN:s redan STRUKTURERADE skadedata (fast statuslista, spelarnamn redan känt via NewsItem.entity_hint)
    -> hög träffsäkerhet, nästan identisk kvalitet till en LLM eftersom datan redan är strukturerad.
  - RotoWire:s konsekventa rubrikformat "Spelarnamn: Status för Datum" (verifierat live 2026-11-29:
    "Daniel Gafford: Questionable for Monday") -> hög träffsäkerhet via samma mönster.
  - CBS Sports/Google News-fritext utan ett tydligt "Namn: ..."-rubrikmönster -> hoppas MEDVETET över
    (ingen tillförlitlig namnextraktion utan en LLM) - en känd, accepterad täckningslucka, inte en bugg.
"""
from __future__ import annotations

import logging
import re
from typing import Literal, Optional

from pydantic import BaseModel

from src.data_fetchers.news_aggregator import NewsItem
from src.utils.entity_resolver import normalize_name

log = logging.getLogger(__name__)

StatusLiteral = Literal["CONFIRMED_OUT", "DOUBTFUL", "QUESTIONABLE", "PROBABLE", "HEALTHY", "MTO_WARNING"]
SportLiteral = Literal["NBA", "ATP", "WTA"]


class InjuryFact(BaseModel):
    entity_name: str
    sport: SportLiteral
    status: StatusLiteral
    minutes_limit: Optional[int] = None
    fatigue_flag: bool
    impact_summary: str
    source: str


# ESPN:s egna statusord (verifierat live 2026-11-29: "Out" förekommer) -> vår kanoniska enum.
# En ESPN-status som INTE finns här hoppas över (None) - gissas ALDRIG.
ESPN_STATUS_MAP: dict[str, StatusLiteral] = {
    "out": "CONFIRMED_OUT",
    "injured reserve": "CONFIRMED_OUT",
    "suspended": "CONFIRMED_OUT",
    "suspension": "CONFIRMED_OUT",  # verifierat live 2026-11-30: ESPN använder denna form, inte "suspended"
    "doubtful": "DOUBTFUL",
    "questionable": "QUESTIONABLE",
    "day-to-day": "QUESTIONABLE",
    "game-time decision": "QUESTIONABLE",
    "probable": "PROBABLE",
    "active": "HEALTHY",
}

# Ordning spelar roll: mer specifika/allvarliga mönster kollas före mer generella.
_TEXT_STATUS_PATTERNS: list[tuple[re.Pattern, StatusLiteral]] = [
    (re.compile(r"\bruled out\b|\bout (indefinitely|for the season)\b|\bwill not play\b|\bwon'?t play\b", re.I),
     "CONFIRMED_OUT"),
    (re.compile(r"\bdoubtful\b", re.I), "DOUBTFUL"),
    (re.compile(r"\bquestionable\b|\bgame-time decision\b|\bday-to-day\b", re.I), "QUESTIONABLE"),
    (re.compile(r"\bprobable\b|\bexpected to play\b|\bcleared to play\b", re.I), "PROBABLE"),
    (re.compile(r"\bmedical time ?out\b|\bmto\b", re.I), "MTO_WARNING"),
    (re.compile(r"\breturned to (full )?practice\b|\bcleared( of)? (all )?injury concerns?\b|\bhealthy\b", re.I),
     "HEALTHY"),
]

_FATIGUE_RE = re.compile(
    r"\bfatigue(d)?\b|\bexhaust(ed|ion)\b|\bheavy (workload|minutes)\b|\bback-to-back\b|"
    r"\bfive-set\b|\bthree-hour match\b|\bgrueling\b|\bworn down\b",
    re.I,
)
_MINUTES_LIMIT_RE = re.compile(r"(\d{1,3})[\s-]*minute[s]?[\s-]*(limit|restriction|cap)\b", re.I)

# RotoWire-stil: "Spelarnamn: Resten av meningen" - verifierat mönster, se moduldocstring.
_NAME_PREFIX_RE = re.compile(r"^([A-ZÅÄÖ][\w.''-]+(?: [A-ZÅÄÖ][\w.''-]+){0,3}):\s*(.+)$")

_RSS_SOURCE_SPORT: dict[str, SportLiteral] = {"RSS:rotowire_nba": "NBA", "RSS:cbssports_nba": "NBA"}


def _fatigue_flag(text: str) -> bool:
    return bool(_FATIGUE_RE.search(text))


def _minutes_limit(text: str) -> Optional[int]:
    m = _MINUTES_LIMIT_RE.search(text)
    return int(m.group(1)) if m else None


def _status_from_text(text: str) -> Optional[StatusLiteral]:
    for pattern, status in _TEXT_STATUS_PATTERNS:
        if pattern.search(text):
            return status
    return None


def _classify_espn_injury(item: NewsItem) -> Optional[InjuryFact]:
    """Headline-format från news_aggregator.fetch_espn_injury_news: '{spelare} ({lag}): {status}'."""
    m = re.match(r"^(.+?) \(.+?\): (.+)$", item.headline)
    if not m or item.entity_hint is None:
        return None
    raw_status = m.group(2).strip().lower()
    status = ESPN_STATUS_MAP.get(raw_status)
    if status is None:
        log.info("Okänd ESPN-status %r för %r - hoppar över (gissar aldrig).", raw_status, item.entity_hint)
        return None
    text = f"{item.headline} {item.summary}"
    return InjuryFact(
        entity_name=item.entity_hint, sport="NBA", status=status,
        minutes_limit=_minutes_limit(text), fatigue_flag=_fatigue_flag(text),
        impact_summary=(item.summary or item.headline)[:300], source=item.source,
    )


def _classify_name_prefixed(item: NewsItem, sport: SportLiteral) -> Optional[InjuryFact]:
    m = _NAME_PREFIX_RE.match(item.headline)
    if not m:
        return None
    name, rest = m.group(1), m.group(2)
    text = f"{rest} {item.summary}"
    status = _status_from_text(text)
    if status is None:
        return None
    return InjuryFact(
        entity_name=name, sport=sport, status=status,
        minutes_limit=_minutes_limit(text), fatigue_flag=_fatigue_flag(text),
        impact_summary=(item.summary or rest)[:300], source=item.source,
    )


def classify_news_item(item: NewsItem, tennis_name_index: Optional[dict[str, str]] = None) -> Optional[InjuryFact]:
    """Returnerar None om texten inte entydigt kan tolkas - hellre missa än gissa.

    `tennis_name_index`: valfri {normaliserat_namn: "ATP"|"WTA"} (t.ex. från
    DatabaseManager.get_name_index, en tour i taget) för att slå upp vilken tour en spelare i
    CBS Sports tennis-RSS tillhör - utan den hoppas den källan över (sporten okänd, gissas aldrig).
    """
    if item.source == "ESPN_INJURY":
        return _classify_espn_injury(item)
    if item.source in _RSS_SOURCE_SPORT:
        return _classify_name_prefixed(item, _RSS_SOURCE_SPORT[item.source])
    if item.source == "RSS:cbssports_tennis":
        m = _NAME_PREFIX_RE.match(item.headline)
        if not m or tennis_name_index is None:
            return None
        name = m.group(1)
        tour = tennis_name_index.get(normalize_name(name))
        if tour not in ("ATP", "WTA"):
            return None
        return _classify_name_prefixed(item, tour)  # type: ignore[arg-type]
    # RSS:google_news_x och andra fritextkällor utan tillförlitligt namnmönster -> hoppa över.
    return None


def classify_news_items(
    items: list[NewsItem], tennis_name_index: Optional[dict[str, str]] = None
) -> list[InjuryFact]:
    """Körs post för post - ett oväntat fel för EN nyhet stoppar inte resten av batchen."""
    out: list[InjuryFact] = []
    for item in items:
        try:
            fact = classify_news_item(item, tennis_name_index=tennis_name_index)
        except Exception as exc:  # oväntat fel för just denna post - logga, fortsätt
            log.warning("Regelklassificering kraschade för %r: %s", item.headline, exc)
            continue
        if fact is not None:
            out.append(fact)
    return out
