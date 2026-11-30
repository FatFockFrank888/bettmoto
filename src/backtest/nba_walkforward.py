"""Walk-forward-utvärdering av NBA-modellen på innevarande säsongs avslutade matcher (2026-11-30).

För varje match används BARA data från matcher spelade FÖRE den (ingen framtidsläcka): lagens
senaste <= 30 matcher, ligasnitt och regressionsparametrar skattas om ur samma tidigare data.

Används till två saker:
  1. scripts/nba_backtest.py - rapport rå modell vs regression mot ligasnittet.
  2. --mode update-db - modellens FAKTISKA felspridning (RMSE för marginal och total med regression)
     sparas och används i live som standardavvikelse, istället för de hårdkodade 11.5 / 13.5.
     Verifierat 2026-11-30 på 232 matcher: faktisk spridning 14.5 (marginal) och 19.2 (total) - de
     hårdkodade värdena gjorde modellen för säker och sannolikheterna för extrema (falska edges).

Skadejusteringen ingår inte (historiska skadelistor finns inte gratis) - testet mäter grundmodellen,
vilket gör den uppmätta spridningen något konservativ (skadorna förklarar en del av felen live).
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Callable, Optional

from src.models.nba_era import LeagueTimeline, adjust_game
from src.models.nba_model import NbaTeamInputs, predict_nba_game
from src.models.nba_regression import estimate_params

MIN_PRIOR_GAMES: int = 8
WINDOW: int = 30
MIN_EVALUATED_FOR_SD: int = 100     # färre utvärderade matcher -> spridningen sparas inte


def _prev_day(day: int) -> int:
    return int((datetime.strptime(str(day), "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d"))


def walk_forward(
    games: list, stats_for: Callable[[int], Optional[dict]], denver_team_id: int,
) -> dict[str, dict[str, list[float]]]:
    """games: STAT-API GameRef (avslutade, med slutresultat). stats_for(game_id) -> {team_id:
    (pace, ortg, drtg, possessions)} eller None. Returnerar per läge listor med fel:
      "raw" = råa 30-matcherssnitt (gamla modellen), "reg" = + regression mot ligasnittet,
      "era" = + varje historisk match omräknad till ligans nivå inför matchen (src/models/nba_era.py).
    Strikt utan framtidsläcka: en dags matcher läggs in i historiken först när dagen är slut."""
    games = sorted((g for g in games if g.status == "Final" and g.home_team_score is not None
                    and g.away_team_score is not None), key=lambda g: g.day)
    history: dict[int, list[tuple[int, float, float, float]]] = defaultdict(list)
    res: dict[str, dict[str, list[float]]] = {m: defaultdict(list) for m in ("raw", "reg", "era")}
    params_cache: dict[int, tuple] = {}
    rows_by_game = {g.game_id: stats_for(g.game_id) or {} for g in games}
    timeline = LeagueTimeline([(g.day, v[0], v[1]) for g in games for v in rows_by_game[g.game_id].values()
                               if v and v[0] is not None and v[1] is not None])
    pending: list[tuple[int, tuple]] = []
    current_day = None
    for g in games:
        if g.day != current_day:
            for tid, entry in pending:
                history[tid].append(entry)
            pending, current_day = [], g.day
        h, a = g.home_team_id, g.away_team_id
        hist_h, hist_a = history[h][-WINDOW:], history[a][-WINDOW:]
        if len(hist_h) >= MIN_PRIOR_GAMES and len(hist_a) >= MIN_PRIOR_GAMES:
            if g.day not in params_cache:
                samples = [v[-WINDOW:] for v in history.values() if v]
                n_all = sum(len(v) for v in samples)
                params_cache[g.day] = (estimate_params([[x[2] for x in v] for v in samples]),
                                       estimate_params([[x[3] for x in v] for v in samples]),
                                       sum(x[2] for v in samples for x in v) / n_all,
                                       sum(x[1] for v in samples for x in v) / n_all)
            po, pd_, lg, lg_pace = params_cache[g.day]
            if po is not None and pd_ is not None:
                margin = g.home_team_score - g.away_team_score
                total = g.home_team_score + g.away_team_score
                now = timeline.level_before(g.day)
                for mode in ("raw", "reg", "era"):
                    if mode == "era" and now is None:
                        continue
                    teams = []
                    m_lg, m_pace = (now.ortg, now.pace) if mode == "era" else (lg, lg_pace)
                    for hist in (hist_h, hist_a):
                        n = len(hist)
                        if mode == "era":
                            hist = [(x[0], *adjust_game(x[1], x[2], x[3], timeline.level_at(x[0]), now)) for x in hist]
                        o, d = sum(x[2] for x in hist) / n, sum(x[3] for x in hist) / n
                        if mode in ("reg", "era"):
                            o, d = po.shrink(o, m_lg, n), pd_.shrink(d, m_lg, n)
                        last10 = hist[-10:]
                        teams.append(NbaTeamInputs(pace_last10=sum(x[1] for x in last10) / len(last10),
                                                   pace_season=sum(x[1] for x in hist) / n, ortg=o, drtg=d,
                                                   is_back_to_back=hist[-1][0] == _prev_day(g.day)))
                    r = predict_nba_game(teams[0], teams[1], [], [], "denver" if h == denver_team_id else "",
                                         m_pace, m_lg)
                    p = min(max(r.h2h_win_prob_home, 1e-6), 1 - 1e-6)
                    won = margin > 0
                    res[mode]["m_err"].append(margin - r.margin)
                    res[mode]["t_err"].append(total - r.exp_total_points)
                    res[mode]["logloss"].append(-math.log(p if won else 1 - p))
                    res[mode]["brier"].append((p - won) ** 2)
                    res[mode]["abs_margin"].append(abs(r.margin))
        row = rows_by_game[g.game_id]
        for tid in (h, a):
            v = row.get(tid)
            if v and v[0] is not None and v[1] is not None and v[2] is not None:
                pending.append((tid, (g.day, v[0], v[1], v[2])))
    return res


def rmse(xs: list[float]) -> float:
    return math.sqrt(sum(x * x for x in xs) / len(xs)) if xs else float("nan")


def measured_sds(res: dict[str, dict[str, list[float]]]) -> Optional[tuple[float, float, int]]:
    """(marginal-SD, total-SD, antal) för regressionsmodellen, None om för få utvärderade matcher."""
    errs = res["reg"]["m_err"]
    if len(errs) < MIN_EVALUATED_FOR_SD:
        return None
    return rmse(errs), rmse(res["reg"]["t_err"]), len(errs)
