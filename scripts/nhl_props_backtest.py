"""NHL-propsens walk-forward-backtest (src/backtest/nhl_props_walkforward.py) på riktiga spelarrader.

    python scripts/nhl_backfill.py --players 0 1      # spelarrader till data/nhl_backtest.db (se den filen)
    python scripts/nhl_props_backtest.py --tune       # rutnät på valideringssäsongen 2024-25
    python scripts/nhl_props_backtest.py              # valda parametrar (nhl_pipeline.LIVE_PARAMS) på 2025-27

Parametrarna VÄLJS på 2024-25 och PRÖVAS på senare säsonger. Frånvarojusteringen prövades i tre
varianter (spelarspecifik med/utan, proportionell, faktor per PP-nivå skattad på 2023-24) - ingen
förbättrade PP-poäng/skott på valideringen (se CLAUDE.md avsnitt 23) och den används därför inte.
"""
from __future__ import annotations

import argparse
import itertools
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.backtest.nhl_props_walkforward import calibration, summarize, walk_forward  # noqa: E402
from src.database.db_manager import DatabaseManager  # noqa: E402
from src.props.nhl_model import NhlPropParams  # noqa: E402

DB = Path(__file__).resolve().parents[1] / "data" / "nhl_backtest.db"
VALID = ("2024-10-01", "2025-07-01")
TEST = ("2025-10-01", "2027-07-01")
BASE = replace(NhlPropParams(), absence_mode="off", absent_min_pp_toi=120.0, absent_min_toi=1e9)


def _line(label: str, preds, market: str) -> float:
    s = summarize(preds, market)
    print(f"  {label:44s} {market}: n={s['n']} vs naiv {s['vs_naive']:+.5f} ± {s['se_naive']:.5f} "
          f"({s['vs_naive'] / s['se_naive']:+.1f} SE)  snitt-p {s['mean_p']:.3f} utfall {s['rate']:.3f}", flush=True)
    return s["vs_naive"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tune", action="store_true")
    args = ap.parse_args()
    rows = DatabaseManager(DB).get_nhl_player_games()
    print(f"{len(rows)} spelarrader")
    if args.tune:
        best = BASE
        print("Steg 1: skott - spridning (NB-storlek) x krympning")
        res = []
        for size, k in itertools.product((6.0, 12.0, 25.0, float("inf")), (1.5, 3.0, 6.0)):
            p = replace(best, sog_size=size, k_sog_hours=k)
            res.append((_line(f"storlek {size} k {k}", walk_forward(rows, *VALID, params=p), "sog"), size, k))
        _, size, k = min(res)
        best = replace(best, sog_size=size, k_sog_hours=k)
        print("Steg 2: halveringstider (istid x takt), båda marknaderna")
        res = []
        for th, rh in itertools.product((5.0, 8.0, 15.0), (20.0, 40.0, 80.0)):
            p = replace(best, toi_half_life=th, rate_half_life=rh)
            preds = walk_forward(rows, *VALID, params=p)
            res.append((_line(f"istid {th} takt {rh}", preds, "sog") + _line(f"istid {th} takt {rh}", preds, "ppp"), th, rh))
        _, th, rh = min(res)
        best = replace(best, toi_half_life=th, rate_half_life=rh)
        print("Steg 3: PP-krympning x motståndarfaktorer")
        res = []
        for kp, opp_sog, opp_pp in itertools.product((0.5, 1.0, 2.0), (True, False), (True, False)):
            p = replace(best, k_ppp_hours=kp, use_opp_sog=opp_sog, use_opp_pp=opp_pp)
            preds = walk_forward(rows, *VALID, params=p)
            res.append((_line(f"kpp {kp} motst skott {opp_sog} PP {opp_pp}", preds, "sog")
                        + _line(f"kpp {kp} motst skott {opp_sog} PP {opp_pp}", preds, "ppp"), kp, opp_sog, opp_pp))
        _, kp, opp_sog, opp_pp = min(res)
        best = replace(best, k_ppp_hours=kp, use_opp_sog=opp_sog, use_opp_pp=opp_pp)
        print(f"\nVALT: {best}")
        return
    from src.props.nhl_pipeline import LIVE_PARAMS
    print(f"Parametrar: {LIVE_PARAMS}")
    preds = walk_forward(rows, *TEST, params=LIVE_PARAMS)
    for m in ("sog", "ppp"):
        _line("TEST 2025-27", preds, m)
        print("  kalibrering:", [(round(a, 3), round(b, 3), n) for a, b, n in calibration(preds, m)])


if __name__ == "__main__":
    main()
