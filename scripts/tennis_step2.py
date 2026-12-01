"""Tennissteg 2: nya modeller mot Pinnacles stängning (src/backtest/tennis_harness.py).

    python scripts/tennis_step2.py --tour atp

Allt VÄLJS på 2016-2019 och PRÖVAS på 2020-2025 (aldrig sedda vid valet):
  1. Elo-rutnät (K-kurva, underlagsblandning, lägre nivåers vikt, bäst av 5),
  2. serve/retur-modellens rutnät (steglängder, underlagsvikt, lägre nivåers vikt),
  3. kombination (logistisk, vikter skattade på 2016-19) av bästa Elo och bästa serve/retur,
  4. blandning med marknaden: tillför den nya modellen något som Pinnacle saknar (w > 0)?
"""
from __future__ import annotations

import argparse
import itertools
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.backtest.tennis_harness import EloModel, PointModel, apply_stack, fit_stack, load_history, run_models  # noqa: E402
from src.backtest.tennis_market_backtest import best_blend, bet_sim, evaluate  # noqa: E402

SPLIT = "2020-01-01"


def score(rows, key):
    return evaluate(rows, key).get("pin", {}).get("edge", -9)


def report(label, rows, key, w=1.0):
    e = evaluate(rows, key, w)["pin"]
    b = bet_sim(rows, key, w)
    bet = f" | spel n={b['n']} ROI {b['roi_pct']:+.1f}% värde mot Pinnacle {b['ev_pin_pct']:+.1f}%" if b.get("n") and b.get("ev_pin_pct") is not None else ""
    print(f"  {label:34s} n={e['n']:5d} modell {e['ll_model']:.4f} Pinnacle {e['ll_market']:.4f} fördel {e['edge']:+.4f} ± {2 * e['se']:.4f}{bet}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tour", default="atp")
    args = ap.parse_args()
    tour = args.tour
    hist = load_history(tour)
    print(f"{tour.upper()}: {len(hist)} historiska matcher")

    # 1. Elo-rutnät (en körning med alla varianter)
    # Runda 2: rutnätet utökat där runda 1 slog i kanten (K, beta5) + segermarginal och uppehåll.
    grid = list(itertools.product((75.0, 110.0, 150.0), (0.3, 0.4), (0.4, 0.6), (1.0,), (1.0, 1.25, 1.5), (0.0, 1.0, 2.0),
                                  (0.0, 1.0)))
    models = {f"e{i}": EloModel(k_a=a, k_c=c, alpha=al, k_lower=kl, beta5=b5, mov=mv, inact=ia)
              for i, (a, c, al, kl, b5, mv, ia) in enumerate(grid)}
    out = run_models(tour, models, history=hist)
    early = [r for r in out if r["date"] < SPLIT]
    best_e = max(models, key=lambda k: score(early, f"p_{k}"))
    ENAMES = ('k_a', 'k_c', 'alpha', 'k_lower', 'beta5', 'mov', 'inact')
    print(f"Bästa Elo (2016-19): {dict(zip(ENAMES, grid[int(best_e[1:])]))}"
          f"  fördel {score(early, 'p_' + best_e):+.4f}")

    # 2. serve/retur-rutnät
    pgrid = list(itertools.product((0.0005, 0.001, 0.002), (0.001, 0.002, 0.004), (0.5,), (0.5, 1.0)))
    pmodels = {f"q{i}": PointModel(eta=e, eta_srf=es, lam=lm, lower_w=lw) for i, (e, es, lm, lw) in enumerate(pgrid)}
    pmodels[best_e] = EloModel(**dict(zip(ENAMES, grid[int(best_e[1:])])))
    out = run_models(tour, pmodels, history=hist)
    early = [r for r in out if r["date"] < SPLIT]
    late = [r for r in out if r["date"] >= SPLIT]
    best_q = max((k for k in pmodels if k.startswith("q")), key=lambda k: score(early, f"p_{k}"))
    print(f"Bästa serve/retur (2016-19): {dict(zip(('eta', 'eta_srf', 'lam', 'lower_w'), pgrid[int(best_q[1:])]))}"
          f"  fördel {score(early, 'p_' + best_q):+.4f}")

    # 3. kombination, vikter skattade på 2016-19
    keys = [f"p_{best_e}", f"p_{best_q}"]
    b = fit_stack(early, keys)
    apply_stack(out, keys, b)
    print(f"Kombinationens vikter (logit): Elo {b[0]:.3f}, serve/retur {b[1]:.3f}")

    print("\nTEST 2020-2025 (aldrig sedda vid valen):")
    report("dagens modell (produktion)", late, "p_model")
    report("bästa Elo", late, f"p_{best_e}")
    report("bästa serve/retur", late, f"p_{best_q}")
    report("kombination", late, "p_stack")
    w = best_blend(early, "p_stack")
    print(f"Blandningsvikt för kombinationen mot Pinnacle (vald 2016-19): {w}")
    if w > 0:
        report(f"blandning w={w}", late, "p_stack", w)


if __name__ == "__main__":
    main()
