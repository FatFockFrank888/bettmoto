"""Walk-forward-rapport för NBA-propsmodellen (src/props/nba_model.py).

    python -X utf8 scripts/props_backtest.py            # utvärdera DEFAULT_PARAMS på testdelen
    python -X utf8 scripts/props_backtest.py --fit      # skatta om alla hyperparametrar på
                                                        # träningsdelen först (och skriv ut dem)
    python -X utf8 scripts/props_backtest.py --on train # rapportera på träningsdelen i stället

Träning = speldagar före backtest.SPLIT_DATE, test = från och med. Hyperparametrarna i
nba_model.DEFAULT_PARAMS är de som --fit gav på träningsdelen, så standardkörningen är ärlig
(inget i testdelen har påverkat något val). Baslinje 2:s fasta NB-form skattas alltid på
träningsdelen. Datat hämtas/cachas av backtest.load_dataset (data/props_backtest_cache/).
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.props import backtest as B  # noqa: E402
from src.props import nba_model as M  # noqa: E402


def _fmt_cmp(r: dict, b: str) -> str:
    v = r[f"vs_{b}"]
    return (f"dLL {v['d_logloss']:+.4f} +- {v['se_logloss']:.4f} ({v['d_logloss'] / v['se_logloss']:+.1f} SE), "
            f"dBrier {v['d_brier']:+.4f} +- {v['se_brier']:.4f}")


def _calib_line(rows: list, min_n: int = 40) -> str:
    big = [(lab, n, p, y) for lab, n, p, y in rows if n >= min_n]
    worst = max(big, key=lambda r: abs(r[2] - r[3])) if big else None
    cells = " ".join(f"{lab[:3]}:{p:.2f}/{y:.2f}(n{n})" for lab, n, p, y in rows)
    return cells + (f"  | störst avvikelse (n>={min_n}): {worst[0]} {worst[2] - worst[3]:+.3f}" if worst else "")


def report(summary: dict, title: str, show_calib: bool) -> None:
    print(f"\n=== {title} ===")
    print(f"{'marknad':6} {'n':>6} {'över%':>6} | {'LL modell':>9} {'LL pois':>8} {'LL L10NB':>8} | "
          f"{'Br modell':>9} {'Br pois':>8} {'Br L10NB':>8}")
    for mk, r in summary.items():
        print(f"{mk:6} {r['n']:6d} {r['base_rate']:6.3f} | {r['model']['logloss']:9.4f} "
              f"{r['pois_season']['logloss']:8.4f} {r['l10_nb']['logloss']:8.4f} | {r['model']['brier']:9.4f} "
              f"{r['pois_season']['brier']:8.4f} {r['l10_nb']['brier']:8.4f}")
    print("\nModell minus baslinje (negativt = modellen bättre), SE = block-bootstrap över speldagar:")
    for mk, r in summary.items():
        print(f"  {mk:5} mot Poisson-säsong: {_fmt_cmp(r, 'pois_season')}")
        print(f"  {'':5} mot L10-NB:         {_fmt_cmp(r, 'l10_nb')}")
    if show_calib:
        print("\nKalibrering (10 %-hinkar, snitt-p / utfall):")
        for mk, r in summary.items():
            for m in B.MODELS:
                print(f"  {mk:5} {m:11} {_calib_line(r['calibration'][m])}")
        print("\nPIT / täckning (perfekt: cov80 0.80, cov50 0.50, chi2 ~9, low10/high10 0.10):")
        for mk, r in summary.items():
            if "pit" not in r:
                continue
            for m in B.MODELS:
                q = r["pit"][m]
                print(f"  {mk:5} {m:11} cov80 {q['cov80']:.3f} cov50 {q['cov50']:.3f} chi2 {q['chi2']:8.1f} "
                      f"low10 {q['low10']:.3f} high10 {q['high10']:.3f}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit", action="store_true", help="skatta om hyperparametrarna på träningsdelen")
    ap.add_argument("--on", choices=("test", "train"), default="test")
    ap.add_argument("--max-fetches", type=int, default=B.MAX_FETCHES)
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    t0 = time.time()
    data = B.load_dataset(max_fetches=args.max_fetches)
    players = data["players"]
    train = B.build_targets(players, end=B.SPLIT_DATE)
    test = B.build_targets(players, start=B.SPLIT_DATE)
    n_games = sum(len(p["games"]) for p in players.values())
    print(f"Dataset: {len(players)} spelare från {len({p['team_id'] for p in players.values()})} lag, "
          f"{n_games} matcher, hämtat {data['fetched_at']} ({data['fetches']} nya hämtningar nu)")
    print(f"Träning: {len(train)} spelarmatcher ({len({t.day for t in train})} speldagar) före {B.SPLIT_DATE}; "
          f"test: {len(test)} ({len({t.day for t in test})} speldagar)")
    priors = B.PriorsCache(players)
    params = M.DEFAULT_PARAMS
    if args.fit:
        print("\nSkattar hyperparametrar på träningsdelen ...")
        params, _ = B.fit_params(players, train, priors)
        print(f"\nSkattade parametrar:\n{params}")
    nb_shape = B.fit_l10_nb_shape(players, train)
    print(f"\nBaslinje L10-NB, fast form per marknad (ML på träningsdelen): "
          f"{ {k: round(v, 1) for k, v in nb_shape.items()} }")
    targets = test if args.on == "test" else train
    res = B.evaluate(players, targets, priors, params, nb_shape)
    report(B.summarize(res, (0,)), f"{args.on.upper()}: linje = floor(median L10) + 0.5", True)
    report(B.summarize(res, (-2, -1, 1, 2)), f"{args.on.upper()}: linjer +-1 och +-2 runt den", False)
    print(f"\nModellversion {M.MODEL_VERSION}, körtid {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
