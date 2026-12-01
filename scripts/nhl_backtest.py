"""NHL-modellens walk-forward-backtest (src/backtest/nhl_walkforward.py) på riktig historik.

    python scripts/nhl_backfill.py            # hämtar historiken först (data/nhl_backtest.db)
    python scripts/nhl_backtest.py --tune     # rutnät på valideringssäsongen 2024-25
    python scripts/nhl_backtest.py            # valda parametrar på testperioden (2025-26 -> idag)

Parametrarna VÄLJS på 2024-25 och PRÖVAS på senare säsonger som valet aldrig sett - samma princip
som tennisens dagsform-skattning. Utskriften är underlaget för nhl_model.LIVE_PARAMS.
"""
from __future__ import annotations

import argparse
import itertools
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.backtest.nhl_walkforward import MARKETS, calibration, summarize, walk_forward  # noqa: E402
from src.database.db_manager import DatabaseManager  # noqa: E402
from src.models.nhl_model import LIVE_PARAMS, NhlParams  # noqa: E402

DB = Path(__file__).resolve().parents[1] / "data" / "nhl_backtest.db"
VALID = ("2024-10-01", "2025-07-01")
TEST = ("2025-10-01", "2027-07-01")


def _scaled(base: NhlParams, model: str, half_life: float, scale: float, gk_scale: float) -> NhlParams:
    sd = {k: v * (gk_scale if k == "gk" else scale) for k, v in base.prior_sd.items()}
    return replace(base, model=model, half_life_days=half_life, prior_sd=sd)


def _report(label: str, preds) -> float:
    s = summarize(preds)
    avg = sum(s[k]["diff"] for k in MARKETS) / len(MARKETS)
    print(f"\n== {label}  (n={len(preds)}, snitt log-loss-skillnad mot baslinje {avg:+.5f})")
    for k in MARKETS:
        r = s[k]
        print(f"  {k:9s} modell {r['ll_model']:.5f}  bas {r['ll_base']:.5f}  diff {r['diff']:+.5f} ± {r['se']:.5f}"
              f"  ({r['diff'] / r['se']:+.1f} SE)  snitt-p {r['mean_p']:.3f} utfall {r['rate']:.3f}")
    return avg


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tune", action="store_true")
    ap.add_argument("--tune2", action="store_true", help="steg 2: sentabellens/målnivåns/oavgjort-andelens halveringstider")
    ap.add_argument("--refit", type=int, default=1)
    args = ap.parse_args()
    recs = DatabaseManager(DB).get_nhl_games()
    print(f"{len(recs)} matcher i {DB.name}")
    if args.tune:
        results = []
        for model, hl, sc, gk in itertools.product(("A", "B"), (60.0, 120.0, 240.0), (0.5, 1.0, 2.0), (0.5, 1.0, 2.0)):
            p = _scaled(NhlParams(), model, hl, sc, gk)
            preds = walk_forward(recs, *VALID, params=p, refit_every_days=7)
            s = summarize(preds)
            avg = sum(s[k]["diff"] for k in MARKETS) / len(MARKETS)
            results.append((avg, model, hl, sc, gk, s["home_win"]["diff"]))
            print(f"{model} hl={hl:5.0f} prior x{sc:.1f} gk x{gk:.1f}: snitt {avg:+.5f}  moneyline {s['home_win']['diff']:+.5f}",
                  flush=True)
        results.sort()
        print("\nBÄST (lägst snitt-log-loss-skillnad):")
        for r in results[:8]:
            print(f"  {r[1]} hl={r[2]:.0f} prior x{r[3]:.1f} gk x{r[4]:.1f}: snitt {r[0]:+.5f} moneyline {r[5]:+.5f}")
        return
    if args.tune2:
        # Steg 2: ligaövergripande nivåer ovanpå steg 1:s val (modell B, halveringstid 240 d).
        results = []
        for late, level, tie in itertools.product((None, 365.0), (None, 60.0), (None, 120.0, 365.0, 1000.0)):
            p = replace(NhlParams(model="B", half_life_days=240.0), late_half_life_days=late,
                        level_half_life_days=level, tie_half_life_days=tie)
            s = summarize(walk_forward(recs, *VALID, params=p, refit_every_days=7))
            avg = sum(s[k]["diff"] for k in MARKETS) / len(MARKETS)
            bias = max(abs(s[k]["mean_p"] - s[k]["rate"]) for k in MARKETS)
            results.append((avg, late, level, tie, bias))
            print(f"sen={late} nivå={level} oavgjort={tie}: snitt {avg:+.5f}  största snedvridning {bias:.3f}", flush=True)
        results.sort(key=lambda r: r[0])
        print("\nBÄST:")
        for r in results[:6]:
            print(f"  sen={r[1]} nivå={r[2]} oavgjort={r[3]}: snitt {r[0]:+.5f} snedvridning {r[4]:.3f}")
        return
    p = LIVE_PARAMS
    print(f"Parametrar: {p}")
    preds = walk_forward(recs, *TEST, params=p, refit_every_days=args.refit)
    _report("TEST, faktiska startmålvakter", preds)
    _report("TEST, målvakt okänd (blandning över senaste starter)",
            walk_forward(recs, *TEST, params=p, refit_every_days=args.refit, goalies="projected"))
    print("\nKalibrering moneyline (snitt modell -> utfall, antal):")
    for m, o, n in calibration(preds, "home_win"):
        print(f"  {m:.3f} -> {o:.3f}  ({n})")
    for key in ("o5.5", "home-1.5"):
        print(f"Kalibrering {key}:")
        for m, o, n in calibration(preds, key, bins=6):
            print(f"  {m:.3f} -> {o:.3f}  ({n})")


if __name__ == "__main__":
    main()
