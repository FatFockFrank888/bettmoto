"""Rapport: walk-forward-backtest av NBA-modellen (se src/backtest/nba_walkforward.py).

    python scripts/nba_backtest.py
"""
from __future__ import annotations

import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

from src.backtest.nba_walkforward import MIN_PRIOR_GAMES, rmse, walk_forward
from src.data_fetchers import stat_api_nba as s
from src.database.db_manager import DatabaseManager


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    db = DatabaseManager()
    season = s.current_nba_season_id()
    games = s.fetch_season_games(season, os.environ["STAT_API_KEY"])
    res = walk_forward(games, db.get_nba_game_team_stats, s.TEAM_IDS["DEN"])
    n = len(res["raw"]["m_err"])
    print(f"Säsong {season}: {n} utvärderade matcher (båda lagen >= {MIN_PRIOR_GAMES} tidigare matcher)\n")
    print(f"{'':30}{'rå modell':>12}{'regression':>12}{'+ ligenivå':>12}")
    for label, key, fn in (("RMSE marginal (poäng)", "m_err", rmse), ("RMSE total (poäng)", "t_err", rmse),
                           ("Snittfel total (bias)", "t_err", _mean), ("Log-loss vinnare", "logloss", _mean),
                           ("Brier vinnare", "brier", _mean), ("Snitt |förutsagd marginal|", "abs_margin", _mean)):
        print(f"{label:30}{fn(res['raw'][key]):12.3f}{fn(res['reg'][key]):12.3f}{fn(res['era'][key]):12.3f}")
    print(f"\nReferens 50/50-gissning: log-loss {-math.log(0.5):.3f}, Brier 0.250")


if __name__ == "__main__":
    main()
