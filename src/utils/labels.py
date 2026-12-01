"""Visningsetiketter (2026-12-01, användarens önskemål): spelet visas kort när match och marknad redan
står bredvid - "Ja"/"Nej" för powerplay-poäng, "Ö 2.5"/"U 2.5" för spelarprops och totaler. Lagspel
(moneyline/handikapp) behåller lagnamnet ("Boston Celtics -5.5"), annars vet man inte vilken sida.

Databasens `selection` ändras INTE (den är nyckeln för spel, Sheets och Telegram-knappar) - bara visningen.
web/index.html har samma regler (shortSel) för sajten.
"""
from __future__ import annotations

from typing import Optional


def _fmt(line: float) -> str:
    return f"{line:.2f}".rstrip("0").rstrip(".") if abs(line - round(line)) > 1e-9 else str(int(round(line)))


def short_selection(market: str, selection: str, pick: Optional[str], line: Optional[float], sport: str) -> str:
    if market == "x12":   # fotbollens 1X2
        return "X" if pick == "Oavgjort" else selection
    if market == "prop_ppp" and pick in ("Over", "Under"):
        return "Ja" if pick == "Over" else "Nej"
    if pick in ("Over", "Under") and line is not None and (market == "totals" or market.startswith("prop_")):
        txt = f"{'Ö' if pick == 'Over' else 'U'} {_fmt(float(line))}"
        return txt + (" games" if sport == "tennis" else "")
    return selection + (" games" if sport == "tennis" and market != "h2h" else "")
