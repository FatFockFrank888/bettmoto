"""Gemensamt för alla tester: inga riktiga nätverksanrop till nyhetsbryggan (Google News -> X) från
live-analysen. Ett test som vill pröva Underdog-besked sätter egna inlägg via monkeypatch."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _offline_news_bridge(monkeypatch):
    import main as app
    monkeypatch.setattr(app, "fetch_google_news_x_bridge", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _offline_nhl_api(monkeypatch):
    """NHL:s API nås aldrig från testerna (update-db/live hämtar annars riktig historik). Tester som
    prövar NHL-hämtningen skickar en egen fetch-funktion."""
    from src.data_fetchers import nhl_api, nhl_stats
    monkeypatch.setattr(nhl_api, "http_get_json", lambda *a, **k: None)
    monkeypatch.setattr(nhl_stats, "http_get_json", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _offline_references(monkeypatch):
    """Referenskällorna (Pinnacle/DraftKings/Smarkets) får aldrig nås från testerna."""
    from src.data_fetchers import references
    monkeypatch.setattr(references, "paced_json", lambda *a, **k: None)
    monkeypatch.delenv("PINNACLE_GUEST_KEY", raising=False)


@pytest.fixture(autouse=True)
def _offline_dk_props(monkeypatch):
    """DraftKings-props (ESPN core-API) nås aldrig från testerna."""
    from src.data_fetchers import dk_props
    monkeypatch.setattr(dk_props, "http_get_json", lambda *a, **k: None)
