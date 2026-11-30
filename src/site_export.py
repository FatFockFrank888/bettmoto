"""Statisk sajt-export (FAS: interface/overlay/livescore, etapp 2). Läser SQLite (öppna/avgjorda
spel) + ESPN:s live-resultat (src/data_fetchers/espn_fetcher.fetch_live_scores), skriver JSON som
web/index.html (ren JS-SPA, inget ramverk - samma mönster som användarens andra projekt,
propsbot) hämtar vid sidladdning. Publiceras via GitHub Pages (.github/workflows/pages.yml).

Döljer ALDRIG data på fel: ett misslyckat livescore-anrop ger en tom lista (sajten visar bara
öppna spel utan livescore-kort) istället för att låta hela byggsteget krascha - samma princip som
övriga delar av projektet (RETURN NULL/skip, gissa aldrig, men stoppa aldrig resten av körningen
för en enskild källas fel).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from src.data_fetchers import espn_fetcher as ef
from src.database.db_manager import DatabaseManager
from src.utils.net_utils import FetchJson, http_get_json

log = logging.getLogger(__name__)

# PENDING överst (det man vill se först), sedan nyast avgjorda.
_STATUS_ORDER: dict[str, int] = {"PENDING": 0, "WON": 1, "LOST": 2, "VOID": 3}


def _bet_to_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "match_id": row["match_id"], "match": row["match_name"], "market": row["market"],
        "selection": row["selection"], "odds": row["odds"], "model_prob": row["model_prob"],
        "edge_pct": row["edge_pct"], "stake_sek": row["stake_sek"], "status": row["status"],
        "profit_sek": row.get("profit_sek"), "created_at": row["created_at"],
    }


def _live_to_json(s: ef.LiveScore) -> dict[str, Any]:
    return {
        "event_id": s.event_id, "state": s.status_state, "period": s.period, "clock": s.display_clock,
        "home": s.home_name, "away": s.away_name, "home_score": s.home_score, "away_score": s.away_score,
        "home_logo": s.home_logo, "away_logo": s.away_logo,
    }


def _sport_payload(db: DatabaseManager, sport: str, live_scores: list[ef.LiveScore], now: datetime) -> dict[str, Any]:
    bets = db.get_recent_analyzed_matches(sport=sport, limit=100)
    bets.sort(key=lambda r: (_STATUS_ORDER.get(r["status"], 9), r["created_at"]))
    return {
        "generated_at": now.isoformat(),
        "live": [_live_to_json(s) for s in live_scores],
        "bets": [_bet_to_json(r) for r in bets],
    }


def _fetch_live_safely(sport: ef.Sport, now: datetime, fetch: FetchJson) -> list[ef.LiveScore]:
    try:
        return ef.fetch_live_scores(sport, now, fetch=fetch)
    except Exception:
        log.exception("Kunde inte hämta %s-livescore - sajten byggs utan den för den sporten.", sport)
        return []


def build_site(
    db: DatabaseManager, out_dir: Path, now: Optional[datetime] = None, web_src: Optional[Path] = None,
    fetch: FetchJson = http_get_json, webhook_url: Optional[str] = None, take_secret: Optional[str] = None,
) -> None:
    """Skriver `out_dir/nba/data.json`, `out_dir/tennis/data.json` och kopierar `web_src/index.html`
    till `out_dir/index.html` - med `__WEBHOOK_URL__`/`__TAKE_SECRET__`-platshållarna ersatta med
    de RIKTIGA värdena (GitHub Secrets vid byggtillfället). Dessa checkas ALDRIG in i repots egen
    `web/index.html` (publik källkod) - bara i den byggda `out_dir/index.html` som faktiskt
    publiceras. `out_dir` skapas om den saknas. Anropas av .github/workflows/pages.yml."""
    now = now or datetime.now(timezone.utc)
    out_dir = Path(out_dir)
    (out_dir / "nba").mkdir(parents=True, exist_ok=True)
    (out_dir / "tennis").mkdir(parents=True, exist_ok=True)

    nba_live = _fetch_live_safely("nba", now, fetch)
    tennis_live = _fetch_live_safely("atp", now, fetch) + _fetch_live_safely("wta", now, fetch)

    (out_dir / "nba" / "data.json").write_text(
        json.dumps(_sport_payload(db, "nba", nba_live, now)), encoding="utf-8")
    (out_dir / "tennis" / "data.json").write_text(
        json.dumps(_sport_payload(db, "tennis", tennis_live, now)), encoding="utf-8")

    web_src = web_src or (Path(__file__).resolve().parent.parent / "web")
    index_src = web_src / "index.html"
    if index_src.exists():
        html = index_src.read_text(encoding="utf-8")
        html = html.replace("__WEBHOOK_URL__", webhook_url or "")
        html = html.replace("__TAKE_SECRET__", take_secret or "")
        (out_dir / "index.html").write_text(html, encoding="utf-8")
    else:
        log.warning("%s saknas - sajten byggs utan startsida.", index_src)
