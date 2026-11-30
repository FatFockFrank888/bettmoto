"""Gemensamt för alla tester: inga riktiga nätverksanrop till nyhetsbryggan (Google News -> X) från
live-analysen. Ett test som vill pröva Underdog-besked sätter egna inlägg via monkeypatch."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _offline_news_bridge(monkeypatch):
    import main as app
    monkeypatch.setattr(app, "fetch_google_news_x_bridge", lambda *a, **k: [])
