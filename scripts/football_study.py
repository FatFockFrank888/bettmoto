"""Fotbollsstudien: slår vår modell stängningsoddsen? (src/backtest/football_walkforward.py)

    python scripts/football_study.py --tune     # inställning på valideringssäsongen 2022-23 (alla ligor)
    python scripts/football_study.py            # vald inställning på testperioden 2023-08 -> idag, per liga

Parametrar och blandningsvikt VÄLJS på 2022-23 och PRÖVAS på senare säsonger som valet aldrig sett.
Marknad = Pinnacles deviggade stängning där den finns (skarpast), annars snittstängningen.
"""
from __future__ import annotations

import argparse
import itertools
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.backtest.football_walkforward import bet_sim, best_blend, logloss_vs_market, walk_forward  # noqa: E402
from src.data_fetchers.football_data import LEAGUES, load  # noqa: E402
from src.models.football_model import FootballParams  # noqa: E402

VALID = ("2022-08-01", "2023-07-01")
TEST = ("2023-08-01", "2027-07-01")
# VALD på 2022-23 (--tune, 18 varianter): bara skottmodellen (B), priorer x2, halveringstid 240 d, Dixon-Coles
# per liga. Även bästa varianten var SÄMRE än stängningen (-0.025 i summerad log-loss-fördel) och den
# optimala blandningsvikten för modellen var 0.0 - se CLAUDE.md avsnitt 24.
CHOSEN = FootballParams(half_life_days=240.0, blend_b=1.0, dc="league",
                        prior_sd={"att": 0.4, "def": 0.4, "satt": 0.3, "sdef": 0.3, "fin": 0.2, "sq": 0.2, "new": 1.0})


def _score(preds) -> float:
    r = logloss_vs_market(preds, "best")
    return r["x12"]["edge"] + r["ou25"]["edge"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tune", action="store_true")
    args = ap.parse_args()
    recs = load()
    print(f"{len(recs)} matcher, {len(LEAGUES)} ligor")
    if args.tune:
        best = FootballParams()
        print("Steg 1: blandning mål/skott x priorskala")
        res = []
        for wb, sc in itertools.product((0.0, 0.5, 1.0), (0.5, 1.0, 2.0)):
            p = replace(best, blend_b=wb, prior_sd={k: (v * sc if k != "new" else v) for k, v in best.prior_sd.items()})
            s = _score(walk_forward(recs, *VALID, params=p))
            res.append((s, wb, sc))
            print(f"  skott-vikt {wb} prior x{sc}: {s:+.5f}", flush=True)
        _, wb, sc = max(res)
        best = replace(best, blend_b=wb, prior_sd={k: (v * sc if k != "new" else v) for k, v in best.prior_sd.items()})
        print("Steg 2: halveringstid x Dixon-Coles")
        res = []
        for hl, dc in itertools.product((120.0, 240.0, 480.0), ("league", "fixed", "off")):
            p = replace(best, half_life_days=hl, dc=dc)
            s = _score(walk_forward(recs, *VALID, params=p))
            res.append((s, hl, dc))
            print(f"  halveringstid {hl} DC {dc}: {s:+.5f}", flush=True)
        _, hl, dc = max(res)
        best = replace(best, half_life_days=hl, dc=dc)
        preds = walk_forward(recs, *VALID, params=best)
        print(f"\nVALT: {best}\nblandningsvikt (modell) på valideringen: {best_blend(preds)}")
        return
    p = CHOSEN
    valid = walk_forward(recs, *VALID, params=p)
    w = best_blend(valid)
    print(f"Parametrar: {p}\nBlandningsvikt för modellen (vald på 2022-23): {w}")
    test = walk_forward(recs, *TEST, params=p)
    print(f"\n{'liga':5s} {'n':>5s} {'1X2 modell-mkt':>22s} {'Ö/U modell-mkt':>22s} {'1X2 blandning':>22s}")
    for lg in sorted(LEAGUES):
        ps = [x for x in test if x.league == lg]
        if not ps:
            continue
        a, b = logloss_vs_market(ps, "best"), logloss_vs_market(ps, "best", w)
        print(f"{lg:5s} {a['x12']['n']:5d} {a['x12']['edge']:+.4f} ± {2 * a['x12']['se']:.4f}   "
              f"{a['ou25']['edge']:+.4f} ± {2 * a['ou25']['se']:.4f}   {b['x12']['edge']:+.4f} ± {2 * b['x12']['se']:.4f}")
    a, b = logloss_vs_market(test, "best"), logloss_vs_market(test, "best", w)
    print(f"ALLA  {a['x12']['n']:5d} {a['x12']['edge']:+.4f} ± {2 * a['x12']['se']:.4f}   "
          f"{a['ou25']['edge']:+.4f} ± {2 * a['ou25']['se']:.4f}   {b['x12']['edge']:+.4f} ± {2 * b['x12']['se']:.4f}"
          f"  (Ö/U blandning {b['ou25']['edge']:+.4f} ± {2 * b['ou25']['se']:.4f})")
    for label, ww in (("ren modell", 1.0), (f"blandning w={w}", w)):
        print(f"\nSpelsimulering ({label}), edge 3.2-11 % mot snittpriset, platt 1 enhet:")
        for m, s in bet_sim(test, w=ww).items():
            ev = f"{s['ev_pin_pct']:+.1f} %" if s["ev_pin_pct"] is not None else "–"
            print(f"  {m:8s} n={s['n']:5d} ROI {s['roi_pct']:+6.1f} % ± {2 * s['se_pct']:.1f}  värde mot Pinnacles stängning {ev} (n={s['n_pin']})")
    print("\nPer liga, blandning, 1X2 + Ö/U-spel (ROI, värde mot Pinnacle):")
    for lg in sorted(LEAGUES):
        ps = [x for x in test if x.league == lg]
        bs = bet_sim(ps, w=w)
        parts = [f"{m} n={s['n']} ROI {s['roi_pct']:+.1f}% EVpin {s['ev_pin_pct']:+.1f}%" for m, s in bs.items()
                 if s["ev_pin_pct"] is not None]
        print(f"  {lg:5s} " + " | ".join(parts))


if __name__ == "__main__":
    main()
