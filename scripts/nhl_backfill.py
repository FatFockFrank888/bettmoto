"""Hämtar NHL-historik (grundserie) till en separat backtest-databas (data/nhl_backtest.db).

    python scripts/nhl_backfill.py                  # 2023-24 .. idag
    python scripts/nhl_backfill.py --from 2024-10-01

Varje match hämtas en gång (nhl_api.update_nhl_games hoppar över redan sparade) - avbryts
körningen fortsätter nästa körning där den slutade. Produktionsdatabasen rörs inte.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.data_fetchers.nhl_api import update_nhl_games, utc_today  # noqa: E402
from src.database.db_manager import DatabaseManager  # noqa: E402

BACKTEST_DB = Path(__file__).resolve().parents[1] / "data" / "nhl_backtest.db"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", default="2023-10-01")
    ap.add_argument("--to", dest="end", default=None)
    ap.add_argument("--db", default=str(BACKTEST_DB), help="databasfil (parallella hämtningar: en fil per säsong)")
    ap.add_argument("--merge", nargs="*", default=None, help="slå ihop dessa databasfiler in i --db och avsluta")
    ap.add_argument("--players", nargs=2, type=int, default=None, metavar=("I", "N"),
                    help="hämta spelarrader för matchdagarna, del I av N (till --db)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db = DatabaseManager(args.db)
    if args.merge is not None:
        for f in args.merge:
            part = DatabaseManager(f)
            for rec in part.get_nhl_games():
                db.save_nhl_game(rec)
            rows = part.get_nhl_player_games()
            by_day: dict[str, list] = {}
            for r in rows:
                by_day.setdefault(r["game_date"], []).append(r)
            for day in part.nhl_player_days():
                db.save_nhl_player_day(day, by_day.get(day, []))
        logging.info("sammanslaget: %d matcher, %d spelardagar i %s", len(db.nhl_game_ids()),
                     len(db.nhl_player_days()), args.db)
        return
    if args.players is not None:
        # Spelarrader (NHL-props) för matchdagarna i backtest-databasen - del i av n (parallella körningar).
        from src.data_fetchers.nhl_stats import fetch_day, game_day_et
        i, n = args.players
        days = sorted({game_day_et(r["start_utc"]) for r in DatabaseManager(BACKTEST_DB).get_nhl_games()})
        mine = [d for k, d in enumerate(days) if k % n == i and d.isoformat() not in db.nhl_player_days()]
        logging.info("del %d/%d: %d matchdagar", i, n, len(mine))
        for d in mine:
            rows = fetch_day(d)
            if rows is None:
                logging.warning("%s ofullständig - hoppar över", d)
                continue
            db.save_nhl_player_day(d.isoformat(), rows)
        logging.info("del %d/%d klar: %d dagar", i, n, len(db.nhl_player_days()))
        return
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end) if args.end else utc_today()
    # en säsong i taget så att framstegen syns och ett avbrott inte kostar mycket
    y = start.year if start.month >= 9 else start.year - 1
    while date(y, 9, 1) <= end:
        s, e = max(start, date(y, 9, 1)), min(end, date(y + 1, 7, 1))
        counts = update_nhl_games(db, s, e, max_games=5000, pause=0.1)
        logging.info("säsong %d-%d: %s (totalt %d matcher sparade)", y, y + 1, counts, len(db.nhl_game_ids()))
        y += 1


if __name__ == "__main__":
    main()
