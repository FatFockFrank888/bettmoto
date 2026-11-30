"""Bokföring av ALLA förslag - botens rekommendationer oavsett om användaren tog dem (2026-12-01).

Användaren: "bara för att jag väljer att inte ta innebär inte det att det inte ska med som underlag".
Riktiga pengar och förslag hålls isär:
  * Tagen    = status PENDING/WON/LOST/VOID - utfallet ÄR det riktiga spelets (status/profit_sek);
  * Ej tagen = status EXPIRED (matchen startade utan "Ta spelet") - rättas ändå, utfallet sparas i
               hypo_status/hypo_profit_sek med den insats förslaget angav;
  * Indragen = status WITHDRAWN (analysen slutade stå för förslaget) - rättas likadant, så att det
               går att se om indragningarna sparar eller kostar pengar;
  * Öppen    = status SUGGESTED (matchen har inte startat).
Skuggspel ingår inte - de har en egen bokföring.
"""
from __future__ import annotations

from typing import Any, Optional

TAKEN = ("PENDING", "WON", "LOST", "VOID")
CATEGORY_SV = {"taken": "Tagen", "untaken": "Ej tagen", "withdrawn": "Indragen", "open": "Öppen"}


def category(row: dict[str, Any]) -> Optional[str]:
    if row.get("is_shadow"):
        return None
    st = row.get("status")
    if st in TAKEN:
        return "taken"
    return {"EXPIRED": "untaken", "WITHDRAWN": "withdrawn", "SUGGESTED": "open"}.get(st)


def outcome(row: dict[str, Any]) -> tuple[Optional[str], Optional[float]]:
    """(WON/LOST/VOID eller None om ännu orättat, resultat i kr)."""
    cat = category(row)
    if cat == "taken":
        return (row["status"], row.get("profit_sek")) if row["status"] != "PENDING" else (None, None)
    if cat in ("untaken", "withdrawn"):
        return row.get("hypo_status"), row.get("hypo_profit_sek")
    return None, None


def as_settled_rows(rows: list[dict[str, Any]], cat: Optional[str] = None) -> list[dict[str, Any]]:
    """Raderna omskrivna så att site_export.ledger kan räkna dem: status/profit = förslagets utfall.
    `cat` = bara en kategori (None = alla förslag)."""
    out = []
    for r in rows:
        c = category(r)
        if c is None or (cat is not None and c != cat):
            continue
        st, profit = outcome(r)
        out.append({**r, "status": st or "PENDING", "profit_sek": profit, "category": c})
    return out
