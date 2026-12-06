"""Manuell rättning av ett enskilt spel (2026-12-06) - när den automatiska rättningen inte hittar matchen
(t.ex. mindre fotbollsligor som varken ESPN eller reservkällan TheSportsDB täcker).

Körs som GitHub Actions-arbetsflödet 'Manuell rättning' (.github/workflows/manual-grade.yml) mot den riktiga
databasen (main.py --mode manual-grade). Samma bokföring som den automatiska rättningen: status/vinst i
databasen, GRADE-webhook till Sheets, resultatbesked i Telegram och synk av modellens bokföring.

Två sätt att ange utfallet:
- Fotboll (1X2, handikapp, totaler): slutresultatet efter 90 min (`home`/`away`) -> samma `settle()` som
  den automatiska rättningen räknar ut WON/LOST/VOID och vinsten.
- Alla sporter: `status` (WON/LOST/VOID) -> vinst = (odds-1)*insats, -insats resp. 0.
Matchen måste peka ut EXAKT ETT öppet spel (delsträng av matchnamnet, ev. marknad); annars rättas inget.
"""
from __future__ import annotations

import logging
from typing import Optional

from src.database.db_manager import DatabaseManager

log = logging.getLogger(__name__)

OPEN = ("PENDING", "SHADOW", "EXPIRED", "WITHDRAWN")


def find_candidates(db: DatabaseManager, query: str, market: Optional[str] = None) -> list[dict]:
    """Öppna spel vars matchnamn innehåller `query` (skiftlägesokänsligt)."""
    q = query.strip().lower()
    out = []
    for status in ("PENDING", "SHADOW"):
        out += db.get_matches_by_status(status)
    out += [r for r in db.get_untaken_to_grade()]
    return [r for r in out if q and q in (r.get("match_name") or "").lower()
            and (not market or r["market"] == market)]


def manual_grade(db: DatabaseManager, query: str, market: Optional[str] = None, home: Optional[int] = None,
                 away: Optional[int] = None, status: Optional[str] = None, webhook_url: Optional[str] = None,
                 webhook_secret: Optional[str] = None) -> dict:
    """Rättar exakt ett spel. Returnerar {'ok': bool, 'msg': str, ...}. Rättar aldrig på tvetydighet."""
    from src.grader import _sport_totals
    from src.notifications.result_notifier import enqueue_result
    from src.sheets_sync.webhook_sender import send_grade_update
    from src.soccer_grader import _side_of, _teams, settle

    status = (status or "").strip().upper() or None
    if status not in (None, "WON", "LOST", "VOID"):
        return {"ok": False, "msg": f"Ogiltig status {status!r} (WON, LOST eller VOID)."}
    if (home is None) != (away is None):
        return {"ok": False, "msg": "Ange båda resultaten (hemma och borta) eller inget av dem."}
    if home is None and status is None:
        return {"ok": False, "msg": "Ange slutresultat (hemma/borta) eller status."}
    cands = find_candidates(db, query, market)
    if len(cands) != 1:
        names = "; ".join(f"{r['match_name']} | {r['market']} | {r['selection']} | {r['status']}" for r in cands) or "inga"
        return {"ok": False, "msg": f"{len(cands)} öppna spel matchar {query!r} (måste vara exakt 1): {names}"}
    r = cands[0]
    if home is not None:
        if r.get("sport") != "soccer":
            return {"ok": False, "msg": "Slutresultat (hemma/borta) stöds bara för fotboll - ange status istället."}
        side = _side_of(r)
        if side is None or (r["market"] != "x12" and r.get("line") is None):
            return {"ok": False, "msg": f"Kan inte tolka spelet ({r['market']}/{r['selection']}) - ange status istället."}
        res, profit = settle(r["market"], side, r.get("line"), home, away, r["odds"], r["stake_sek"])
        h, a = _teams(r)
        score = f"{h} {home} – {away} {a} (90 min, manuellt)"
    else:
        res = status
        profit = {"WON": round((r["odds"] - 1) * r["stake_sek"], 2), "LOST": -r["stake_sek"], "VOID": 0.0}[res]
        score = f"{r['match_name']} (manuellt)"
    if r["status"] in ("EXPIRED", "WITHDRAWN"):
        db.set_hypothetical_result(r["match_id"], r["market"], r["selection"], res, profit)
        return {"ok": True, "msg": f"Hypotetiskt: {r['match_name']} {r['selection']} -> {res} {profit} kr", "status": res, "profit": profit}
    if not db.update_match_result(r["match_id"], r["market"], r["selection"], res, profit):
        return {"ok": False, "msg": "Databasen uppdaterades inte (raden saknas?)."}
    if not r.get("is_shadow"):
        enqueue_result(db, r, res, profit, None, None, totals_fn=_sport_totals(db), score=score)
        if webhook_url:
            send_grade_update(r["match_id"], r["market"], r["selection"], res, profit, r["sport"], webhook_url,
                              secret=webhook_secret)
    return {"ok": True, "msg": f"{r['match_name']} {r['selection']} -> {res} {profit} kr", "status": res, "profit": profit}
