"""Live-analys av NHL-props (2026-12-01): skott på mål och powerplay-poäng (src/props/nhl_model.py) mot
Kambis deviggade pris. Samma stealth och bevisregel som NBA-propsen (src/props/pipeline.py):
fönster 30-90 min före start, edge 3.2-10 %, högst ett spel per match, gemensam dagskvot för alla
props, 0.20 Kelly med tak 1 % - och en marknad ger RIKTIGA förslag först när den finns i
NHL_PROPS_LIVE_MARKETS (tom = allt skuggspel "unvalidated" + modell mot marknad-rader).

Spelare: Kambis namn mot matchens två NHL-trupper (rapidfuzz >= 88 %, exakt en träff). Skador ur
ESPN:s NHL-lista: Out/Injured Reserve -> spelaren analyseras inte; Day-To-Day m.fl. -> bara skugga.
Ny frånvaro av en ORDINARIE POWERPLAY-SPELARE i laget (>= 2 min PP-istid i snitt senaste 10, spelade
någon av lagets 3 senaste matcher, står som Out/IR) -> lagets props blir bara skuggspel
("teammate_out"). Backtestet (CLAUDE.md avsnitt 23): andra femmans spelare får ~27 % mer PP-tid, men
VEM som flyttas upp går inte att förutsäga ur historiken - ingen justering förbättrade prognosen.
Marknaden ser kvällens femmor efter morgonträningen; det gör inte vi.
OBS: utan gratis källa för kvällens uppställning upptäcks inte en "healthy scratch" - bara skadelistan.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from rapidfuzz import fuzz, process

from src.agents.decision_engine import DecisionResult, KeyFactor, evaluate_bet
from src.data_fetchers import espn_fetcher as ef
from src.props.kambi_props import MARKET_LABELS_SV, PropLine
from src.props.nhl_model import LeagueContext, NhlPropParams, project
from src.props.pipeline import _book_for, _stake_cap
from src.utils.entity_resolver import normalize_name

log = logging.getLogger(__name__)

SPORT = "nhlprops"
NHL_PROPS_LIVE_MARKETS: frozenset[str] = frozenset()     # tom = bara skugga (se moduldocstring)
# VALDA på valideringssäsongen 2024-25 (scripts/nhl_props_backtest.py --tune, 33 varianter i tre steg):
# negativ binomial storlek 6, istid halveringstid 8 matcher, takt 80 matcher, krympning 3 resp. 1 pseudotimme,
# motståndarens släppta skott PÅ, motståndarens utvisningar/boxplay AV (försämrade PP-poängen).
LIVE_PARAMS = NhlPropParams(toi_half_life=8.0, rate_half_life=80.0, k_sog_hours=3.0, k_ppp_hours=1.0, sog_size=6.0,
                            use_opp_sog=True, use_opp_pp=False, absence_mode="off", absent_min_pp_toi=120.0,
                            absent_min_toi=float("inf"))
NAME_SCORE = 88.0
OUT_STATUSES = ("out", "injured reserve", "long term injured reserve", "suspension", "suspended")
ROLE_PP_TOI = 60.0
ROLE_TOI = 900.0


@dataclass
class NhlPropGame:
    espn_id: str
    nhl_game_id: int
    name: str
    start: datetime
    home: dict                           # {"abbr": NHL-förkortning, "name", "espn_abbr"}
    away: dict
    lines: list[PropLine]
    rosters: dict[str, list[dict]]       # {"home"/"away": [{"id", "name", "pos"}]} (NHL)
    injuries: dict[str, list[tuple[str, str]]] = field(default_factory=dict)   # side -> [(namn, status)]


def match_player(name: str, rosters: dict[str, list[dict]]) -> Optional[tuple[str, int]]:
    q = normalize_name(name)
    hits = []
    for side, roster in rosters.items():
        idx = {normalize_name(p["name"]): p["id"] for p in roster}
        if q in idx:
            hits.append((side, idx[q], 100.0))
            continue
        h = process.extractOne(q, list(idx), scorer=fuzz.token_sort_ratio, score_cutoff=NAME_SCORE)
        if h:
            hits.append((side, idx[h[0]], float(h[1])))
    if len(hits) == 1:
        return hits[0][0], int(hits[0][1])
    if len(hits) == 2 and hits[0][2] != hits[1][2]:
        best = max(hits, key=lambda h: h[2])
        return best[0], int(best[1])
    return None


def injury_status(name: str, injuries: list[tuple[str, str]]) -> Optional[str]:
    """'out' / 'questionable' / None - ESPN-namnet mot spelarens namn (exakt eller >= 88 %)."""
    q = normalize_name(name)
    for inj_name, status in injuries:
        n = normalize_name(inj_name)
        if n == q or fuzz.token_sort_ratio(n, q) >= NAME_SCORE:
            return "out" if status.strip().lower() in OUT_STATUSES else "questionable"
    return None


def new_absences(side: str, game: NhlPropGame, team_games: dict[int, dict], hist: dict[int, list[dict]]
                 ) -> list[tuple[int, str]]:
    """Lagkamrater med roll (PP-istid >= 1 min eller istid >= 15 min, senaste 10) som spelat någon av
    lagets 3 senaste matcher men står som Out/IR hos ESPN - deras frånvaro är NY för modellen."""
    out_names = [n for n, st in game.injuries.get(side, []) if st.strip().lower() in OUT_STATUSES]
    if not out_names:
        return []
    recent = sorted(team_games.values(), key=lambda g: g["date"])[-3:]
    result = []
    for pid in {p for g in recent for p in g["players"]}:
        h = hist.get(pid, [])[-10:]
        if not h or not (sum(x["pp_toi"] for x in h) / len(h) >= LIVE_PARAMS.absent_min_pp_toi
                         or sum(x["toi"] for x in h) / len(h) >= LIVE_PARAMS.absent_min_toi):
            continue
        name = h[-1]["name"]
        if injury_status(name, [(n, "out") for n in out_names]) == "out":
            result.append((pid, name))
    return sorted(result)


def evaluate_game(game: NhlPropGame, hist: dict[int, list[dict]], team_games: dict[str, dict[int, dict]],
                  ctx: LeagueContext, bankroll_sek: float, params: NhlPropParams = LIVE_PARAMS,
                  ) -> tuple[list[DecisionResult], list[dict], dict[str, str], dict]:
    """(beslut för båda sidor av varje linje, modell-mot-marknad-rader, {match_id: skuggskäl}, räknare)."""
    counts = {"lines": len(game.lines), "unmatched_player": 0, "out": 0, "no_projection": 0, "evaluated": 0,
              "out_ids": set(), "unpriced_ids": set()}
    decisions: list[DecisionResult] = []
    snapshots: list[dict] = []
    reasons: dict[str, str] = {}
    day = game.start.date().isoformat()
    absences = {s: new_absences(s, game, team_games.get(game.home["abbr"] if s == "home" else game.away["abbr"], {}), hist)
                for s in ("home", "away")}
    cache: dict[int, tuple] = {}
    for ln in game.lines:
        hit = match_player(ln.player, game.rosters)
        if hit is None:
            counts["unmatched_player"] += 1
            continue
        side, pid = hit
        mid = f"{game.espn_id}:{pid}:{game.nhl_game_id}"
        status = injury_status(ln.player, game.injuries.get(side, []))
        if status == "out":
            counts["out"] += 1
            counts["out_ids"].add(mid)
            continue
        team, opp = (game.home, game.away) if side == "home" else (game.away, game.home)
        if pid not in cache:
            h = [r for r in hist.get(pid, []) if r["game_date"] < day]
            proj = project(h, ctx, opp["abbr"], side == "home", params) if h else None
            names = [n for a, n in absences[side] if a != pid]
            cache[pid] = (proj, h, bool(names), names)
        proj, h, has_absence, absent_names = cache[pid]
        p_over = proj.p_over(ln.market, ln.line) if proj is not None else None
        if p_over is None or not (0.0 < p_over < 1.0):
            counts["no_projection"] += 1
            counts["unpriced_ids"].add(mid)
            continue
        counts["evaluated"] += 1
        label = MARKET_LABELS_SV[ln.market].lower()
        mean = proj.mean_sog if ln.market == "sog" else proj.mean_ppp
        stat = "sog" if ln.market == "sog" else "pp_points"
        items = [{"label": f"{r['game_date'][8:10]}/{r['game_date'][5:7]}", "value": r[stat],
                  "hit": True if r[stat] > ln.line else False if r[stat] < ln.line else None} for r in h[-10:][::-1]]
        analysis = {"participants": [{"name": ln.player, "logo": ef.team_logo_url("nhl", team.get("espn_abbr"))}],
                    "context": {"tournament": game.name, "surface": label, "best_of": "–"},
                    "expected": {f"Förväntat {label} (modell)": round(mean, 2),
                                 "Förväntad istid (min)": round(proj.exp_toi / 60, 1),
                                 "Förväntad PP-istid (min)": round(proj.exp_pp_toi / 60, 1)},
                    "series": [{"title": f"Senaste {len(items)} matcherna – {label} mot {ln.line:g}", "market": "totals",
                                "line": ln.line, "items": items, "n": len(items),
                                "hits": sum(1 for i in items if i["hit"] is True)}],
                    "unit": label, "prices": [{"bookmaker": b, "odds": o} for b, o, _u in ln.prices],
                    "n_bookmakers": ln.n_books, "player_name": ln.player, "game_id": game.espn_id,
                    "nhl_game_id": game.nhl_game_id}
        snapshots.append({"match_id": mid, "sport": SPORT, "market": f"prop_{ln.market}",
                          "selection": f"{ln.player} över {ln.line:g} {label}", "pick": "Over", "line": ln.line,
                          "model_prob": p_over, "no_vig_prob": ln.p_over, "odds": ln.over_price,
                          "start_time": game.start.isoformat()})
        flags = []
        if status == "questionable":
            flags.append(f"{ln.player}: osäker inför matchen (ESPN)")
        if has_absence:
            flags.append(f"Ny frånvaro i laget: {', '.join(absent_names)} (ordinarie i powerplay) - vem som "
                         "flyttas upp vet bara marknaden, bara skuggspel")
        for pick, p, price, book in (("Over", p_over, ln.over_price, ln.over_book),
                                     ("Under", 1 - p_over, ln.under_price, ln.under_book)):
            books = [b for b, o, u in ln.prices if (o if pick == "Over" else u) == price] or [book]
            word = ("ja" if pick == "Over" else "nej") if ln.market == "ppp" else ("över" if pick == "Over" else "under")
            sel = f"{ln.player} {word} {label}" if ln.market == "ppp" else f"{ln.player} {word} {ln.line:g} {label}"
            d = evaluate_bet(match_id=mid, sport=SPORT, match_name=f"{ln.player} ({game.name})",
                             market=f"prop_{ln.market}", selection=sel, best_price=price,
                             no_vig_prob=ln.p_over if pick == "Over" else 1 - ln.p_over, model_prob=p,
                             bankroll_sek=bankroll_sek,
                             key_diagnostics={"mean": KeyFactor(f"Förväntat {label}", mean, ""),
                                              "pp": KeyFactor("Förväntad PP-istid", proj.exp_pp_toi / 60, " min")},
                             line=ln.line, pick=pick, bookmaker=_book_for(mid + pick, books),
                             start_time=game.start.isoformat(), analysis=analysis, extra_risk_flags=flags)
            decisions.append(_stake_cap(d, bankroll_sek))
        if status == "questionable":
            reasons[mid] = "questionable"
        elif has_absence:
            reasons[mid] = "teammate_out"
    return decisions, snapshots, reasons, counts
