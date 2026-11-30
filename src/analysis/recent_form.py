"""Analysvyns underlag (etapp 3): "hur ofta klarar de linjen" - senaste N avslutade matcherna för
lagen/spelarna i ett spel, utvärderade mot EXAKT den linje spelet gäller.

VIKTIGT (dokumenterat, inte dolt): serierna är BESKRIVANDE underlag för användaren - de används
INTE av modellen och påverkar aldrig sannolikhet, edge eller insats. Modellens sannolikhet kommer
enbart från nba_model.py / tennis_model.py + tennis_lines.py. Serierna visar historik mot linjen,
och historik mot en linje är ett svagt mått (motståndet varierar) - därför visas de bredvid
modellens siffror, inte istället för dem.

Data (verifierat live 2026-11-30, inget gissat):
  * NBA: STAT-API:s `games` har `home_team_score`/`away_team_score` per avslutad match (status
    "Final") - samma anrop som redan görs för pace/ORtg (stat_api_nba.fetch_team_games), inga
    extra API-anrop.
  * Tennis: tennis_players.recent_matches_json (byggs av --mode update-db ur Sackmanns score-
    strängar + ESPN:s linescores, se tennis_biometrics_loader.build_recent_matches).
"""
from __future__ import annotations

from typing import Any, Literal, Optional, Sequence, TypedDict

Perspective = Literal["pick", "opponent"]


class GameRow(TypedDict):
    label: str      # t.ex. "27/11 vs MIA" eller "27/11 Pegula"
    own: int        # lagets/spelarens poäng eller games
    opp: int        # motståndarens


def _hit(value: float, threshold: float, above: bool) -> Optional[bool]:
    if abs(value - threshold) < 1e-9:
        return None          # exakt på linjen = push
    return value > threshold if above else value < threshold


def build_series(
    title: str, games: Sequence[GameRow], market: str, line: Optional[float],
    total_side: Optional[str] = None, perspective: Perspective = "pick",
) -> dict[str, Any]:
    """En serie för analysvyn. `perspective`:
         "pick"     - raderna gäller laget/spelaren spelet är PÅ (täcker hen linjen?)
         "opponent" - raderna gäller motståndaren; `hit` = motståndaren hade INTE täckt den
                      speglade linjen (dvs. utfallet hade gått vår väg).
    totals: raderna är matchtotaler (own + opp), `hit` mot linjen i spelets riktning."""
    items: list[dict[str, Any]] = []
    for g in games:
        if market == "totals":
            value = float(g["own"] + g["opp"])
            hit = _hit(value, float(line), above=(total_side == "over"))   # type: ignore[arg-type]
        else:
            value = float(g["own"] - g["opp"])
            threshold = -float(line) if (market == "spreads" and line is not None) else 0.0
            if perspective == "opponent":
                # motståndaren täcker speglad linje om value - line > 0  =>  vår träff om value < line
                threshold = float(line) if (market == "spreads" and line is not None) else 0.0
                hit = _hit(value, threshold, above=False)
            else:
                hit = _hit(value, threshold, above=True)
        items.append({"label": g["label"], "value": value, "hit": hit})
    decided = [i for i in items if i["hit"] is not None]
    return {
        "title": title, "market": market, "line": line, "perspective": perspective,
        "items": items, "hits": sum(1 for i in decided if i["hit"]), "n": len(decided),
    }


def nba_recent_games(
    games: Sequence[Any], team_id: int, id_to_abbr: dict[int, str], n: int = 10,
) -> list[GameRow]:
    """Senaste n avslutade ("Final") matcherna med kända slutresultat, nyast först."""
    rows: list[GameRow] = []
    for g in games:   # stat_api_nba.GameRef, redan sorterade nyast först
        if g.status != "Final" or g.home_team_score is None or g.away_team_score is None:
            continue
        home = g.home_team_id == team_id
        if not home and g.away_team_id != team_id:
            continue
        opp_id = g.away_team_id if home else g.home_team_id
        day = str(g.day)
        label = f"{day[6:8]}/{day[4:6]} {'vs' if home else '@'} {id_to_abbr.get(opp_id, '?')}"
        own, opp = (g.home_team_score, g.away_team_score) if home else (g.away_team_score, g.home_team_score)
        rows.append(GameRow(label=label, own=int(own), opp=int(opp)))
        if len(rows) >= n:
            break
    return rows


def tennis_recent_games(recent: Sequence[dict[str, Any]], best_of: int, n: int = 10) -> list[GameRow]:
    """Ur tennis_players.recent_matches_json - bara matcher med SAMMA best-of som den kommande
    matchen (en femsetare har helt andra totaler än en tresetare)."""
    rows: list[GameRow] = []
    for m in recent:
        if m.get("bo") != best_of:
            continue
        d = str(m.get("d", ""))
        label = f"{d[8:10]}/{d[5:7]} {m.get('opp', '?')}".strip()
        rows.append(GameRow(label=label, own=int(m["gw"]), opp=int(m["gl"])))
        if len(rows) >= n:
            break
    return rows


def analysis_payload(
    market: str, side: str, line: Optional[float], pick_title: str, opp_title: str,
    pick_games: Sequence[GameRow], opp_games: Sequence[GameRow], expected: dict[str, float],
    unit: str,
) -> dict[str, Any]:
    """Komplett analys-JSON för ETT spel: två serier (laget/spelaren + motståndaren, eller båda
    lagens matchtotaler för totals) och modellens förväntade värden."""
    if market == "totals":
        series = [
            build_series(f"{pick_title} - matchtotaler", pick_games, market, line, total_side=side),
            build_series(f"{opp_title} - matchtotaler", opp_games, market, line, total_side=side),
        ]
    else:
        series = [
            build_series(f"{pick_title} - marginal", pick_games, market, line, perspective="pick"),
            build_series(f"{opp_title} - marginal", opp_games, market, line, perspective="opponent"),
        ]
    return {"series": series, "expected": expected, "unit": unit}
