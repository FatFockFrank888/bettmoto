"""Delad HTTP-hjälp för alla data_fetchers: GET med retries, text/JSON.

Extraherad från src/data_fetchers/tennis_biometrics_loader.py (Fas 2) så att Fas 4:s nya
fetchers (ESPN, nyheter, odds) inte duplicerar samma retry-logik.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Callable, Optional

import requests

log = logging.getLogger(__name__)

FetchText = Callable[[str], Optional[str]]
FetchJson = Callable[[str], Optional[dict]]

DEFAULT_USER_AGENT = "BettMoto/1.0 (+quantitative sports analysis engine)"


def http_get_text(url: str, retries: int = 2, timeout: int = 30) -> Optional[str]:
    """GET som text. None vid 404 eller om alla försök misslyckas (RETURN NULL, gissa aldrig)."""
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, timeout=timeout, headers={"User-Agent": DEFAULT_USER_AGENT})
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.text
        except requests.RequestException as exc:
            log.warning("GET %s misslyckades (försök %d): %s", url, attempt + 1, exc)
            time.sleep(1.5 * (attempt + 1))
    return None


def http_get_json(url: str) -> Optional[dict]:
    text = http_get_text(url)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        log.warning("Ogiltig JSON från %s", url)
        return None


FetchJsonAuth = Callable[[str, str], Optional[dict]]


def http_get_json_bearer(url: str, token: str, retries: int = 2, timeout: int = 15) -> Optional[dict]:
    """GET med `Authorization: Bearer <token>`. Delad av src/data_fetchers/live_tennis_api.py och
    stat_api_nba.py (Fas 5 uppföljning) - två oberoende tredjeparts-API:er med samma auth-stil.
    404 -> None. 401 -> loggar fel (fel/saknad nyckel), None. 429 -> väntar och försöker igen,
    ger upp (None) efter sista försöket. Kraschar aldrig på ett nätverksfel."""
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
            if resp.status_code == 404:
                return None
            if resp.status_code == 401:
                log.error("GET %s: ogiltig/saknad API-nyckel (401).", url)
                return None
            if resp.status_code == 429:
                if attempt < retries:
                    log.warning("GET %s: rate limit (429), försök %d.", url, attempt + 1)
                    time.sleep(2.0 * (attempt + 1))
                    continue
                log.warning("GET %s: rate limit (429) kvarstod efter %d försök.", url, attempt + 1)
                return None
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            log.warning("GET %s misslyckades (försök %d): %s", url, attempt + 1, exc)
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    return None
