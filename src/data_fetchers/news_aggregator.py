"""Nyhetsaggregering (FAS 4): kombinerar tre VERIFIERADE gratiskällor (ingen död Nitter-länk):
  (a) ESPN:s strukturerade NBA-skaderapporter (återanvänder espn_fetcher.fetch_nba_injuries).
  (b) Öppna sport-RSS: RotoWire NBA + CBS Sports NBA/Tennis.
  (c) Google News RSS-brygga riktad mot verifierade X/Twitter-konton (URL:en i master-specen).

Alla URL:er nedan är EMPIRISKT VERIFIERADE 2026-11-29/30 (riktig GET, status 200, äkta
artikelinnehåll). RotoWire har INGEN tennis-feed - dess sport-parameter faller TYST tillbaka till
en generisk NFL-feed för okända värden som "TENNIS"/"ATP"/"WTA" (verifierat och därför undvikt;
RotoWire används bara för NBA). CBS Sports täcker både NBA och tennis.

Levererar bara RÅA nyhetstextblurbar - ingen tolkning/normalisering av status. Det gör
src/agents/haiku_cleaner.py (FAS 4 punkt 4), inte den här modulen.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import feedparser

from src.data_fetchers.espn_fetcher import fetch_nba_injuries
from src.utils.net_utils import FetchJson, FetchText, http_get_json, http_get_text

log = logging.getLogger(__name__)

# Verifierade 2026-11-29/30 (riktig GET, status 200, äkta artikelinnehåll - inte en tyst fallback).
# OBS: cbssports.com/rss/headlines/<kategori> är i PRAKTIKEN samma generiska "CBS Sports Headlines"-
# flöde för alla kategorier (bekräftat: feed.title == "CBS Sports Headlines" oavsett kategori i URL:en,
# och ett stickprov i tennis-varianten innehöll en ren MLB/NFL-rubrik) - INTE strikt serverfiltrerat.
# path_filter (substrängsmatchning mot artikel-URL:en, t.ex. "/tennis/") används därför som ett
# deterministiskt klientfilter för att rensa bort uppenbart irrelevanta rubriker innan Haiku-agenten
# ser dem. RotoWire:s NBA-feed är redan korrekt filtrerad server-side (verifierat) och behöver ingen.
RSS_FEEDS: dict[str, tuple[str, Optional[str]]] = {
    "rotowire_nba": ("https://www.rotowire.com/rss/news.php?sport=NBA", None),
    "cbssports_nba": ("https://www.cbssports.com/rss/headlines/nba", "/nba/"),
    "cbssports_tennis": ("https://www.cbssports.com/rss/headlines/tennis", "/tennis/"),
}
# Kontot heter @UnderdogNBA (rättat 2026-11-30, användaren pekade ut x.com/UnderdogNBA - tidigare
# stod "Underdog__NBA" här, ett konto som inte finns). Verifierat live: site:x.com+UnderdogNBA ger
# 100 riktiga inlägg (spelarrader, skadebesked) via Google News - x.com själv kräver inloggning.
GOOGLE_NEWS_X_BRIDGE = (
    "https://news.google.com/rss/search?q=site:x.com+ShamsCharania+OR+UnderdogNBA"
    "+OR+josemorgado+OR+BenRothenberg+when:1d"
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class NewsItem:
    source: str                        # "ESPN_INJURY" | "RSS:<feed_key>" | "RSS:google_news_x"
    headline: str
    summary: str
    url: Optional[str]
    published_at: Optional[datetime]
    entity_hint: Optional[str] = None  # spelarnamn när källan ger det direkt (ESPN), annars None


def _strip_html(text: str) -> str:
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", text)).strip()


def fetch_rss_news(
    url: str, source_label: str, fetch: FetchText = http_get_text, path_filter: Optional[str] = None
) -> list[NewsItem]:
    """Hämtar och parsar en RSS-feed till NewsItem-objekt. Tom lista (INTE krasch) vid nätverksfel
    eller trasig feed - en enskild källas problem ska inte stoppa hela aggregeringen.

    `path_filter`: behåll bara poster vars länk innehåller denna delsträng (t.ex. "/tennis/").
    Används för CBS Sports generiska headlines-feed, se kommentar vid RSS_FEEDS ovan.
    """
    text = fetch(url)
    if text is None:
        log.warning("RSS-feed %s (%s) ej nåbar.", source_label, url)
        return []
    parsed = feedparser.parse(text)
    if parsed.bozo and not parsed.entries:
        log.warning("RSS-feed %s gick inte att tolka: %s", source_label, parsed.get("bozo_exception"))
        return []
    out = []
    for e in parsed.entries:
        link = e.get("link")
        if path_filter is not None and (link is None or path_filter not in link):
            continue
        published = None
        if getattr(e, "published_parsed", None):
            published = datetime(*e.published_parsed[:6], tzinfo=timezone.utc)
        out.append(NewsItem(
            source=f"RSS:{source_label}", headline=_strip_html(e.get("title", "")),
            summary=_strip_html(e.get("summary", "")), url=link, published_at=published,
        ))
    return out


def fetch_espn_injury_news(fetch: FetchJson = http_get_json) -> list[NewsItem]:
    """Återanvänder espn_fetcher.fetch_nba_injuries (redan verifierad) istället för att duplicera
    ESPN-parsningen - konverterar bara till det gemensamma NewsItem-formatet."""
    reports = fetch_nba_injuries(fetch=fetch)
    out = []
    for r in reports:
        out.append(NewsItem(
            source="ESPN_INJURY", headline=f"{r.player_name} ({r.team_name}): {r.status}",
            summary=r.long_comment or r.short_comment, url=None, published_at=r.date,
            entity_hint=r.player_name,
        ))
    return out


def fetch_google_news_x_bridge(fetch: FetchText = http_get_text) -> list[NewsItem]:
    return fetch_rss_news(GOOGLE_NEWS_X_BRIDGE, "google_news_x", fetch=fetch)


def aggregate_news(fetch_text: FetchText = http_get_text, fetch_json: FetchJson = http_get_json) -> list[NewsItem]:
    """Kombinerar alla tre källor till en enda lista. Varje källas fel är redan isolerat ovan
    (en trasig RSS-feed eller otillgänglig ESPN stoppar inte de andra källorna)."""
    items: list[NewsItem] = []
    items += fetch_espn_injury_news(fetch=fetch_json)
    for key, (url, path_filter) in RSS_FEEDS.items():
        items += fetch_rss_news(url, key, fetch=fetch_text, path_filter=path_filter)
    items += fetch_google_news_x_bridge(fetch=fetch_text)
    return items
