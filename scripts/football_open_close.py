"""Fotboll, steg A (2026-12-02): öppning -> stängning. Var finns kanten mot Pinnacles stängning?

    python scripts/football_open_close.py            # alla ligor, 2019/20 -> idag (modelldelen: test 2023-08 ->)

Del 1 - MJUKT PRIS MOT SKARP STÄNGNING (ingen modell): spel på bästa/snitt-priset (tidigt, många bolag) när det
  har värde 2-10 % mot Pinnacles TIDIGA deviggade pris; utfall = CLV mot Pinnacles stängning (odds x p_stäng - 1)
  och ROI. Uppdelat på ligagrupp, oddsband och värdeband. Max-priset är en ÖVERDRIVEN proxy för Kambi (bästa av
  många bolag), snittpriset en försiktig - sanningen ligger mellan; Kambi mäts live (engine_shadow).
Del 2 - MODELLENS ROLL: ger modellen information om utfallet utöver Pinnacles tidiga pris? Blandningsvikt
  vald på 2022-23, prövad 2023-08 ->: log-loss för (tidig Pinnacle) mot blandning(tidig, modell), parad skillnad.
  Samma test mot STÄNGNINGEN som mål: förutsäger modellen stängningens rörelse?
"""
from __future__ import annotations

import math
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.backtest.football_walkforward import _blend, _outcome, devig, walk_forward  # noqa: E402
from src.data_fetchers.football_data import load  # noqa: E402
from scripts.football_study import CHOSEN, TEST, VALID  # noqa: E402

TOP5 = {"E0", "D1", "I1", "SP1", "F1"}
VALUE_LO, VALUE_HI = 0.02, 0.10
ODDS_LO, ODDS_HI = 1.40, 6.00


def _mean_se(xs: list[float]) -> tuple[float, float]:
    n = len(xs)
    if n < 2:
        return (xs[0] if xs else float("nan")), float("nan")
    m = sum(xs) / n
    return m, math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1) / n)


def _fmt(xs: list[float]) -> str:
    if not xs:
        return "n=0"
    m, se = _mean_se(xs)
    return f"n={len(xs):6d}  {100 * m:+6.2f} % ± {200 * se:4.2f}  (t={m / se if se == se and se > 0 else float('nan'):+.1f})"


def part1(recs: list[dict]) -> None:
    for soft in ("max", "avg"):
        print(f"\n=== DEL 1: mjukt pris = {soft.upper()} (tidigt), värde 2-10 % mot Pinnacles tidiga pris, odds {ODDS_LO}-{ODDS_HI} ===")
        clv: defaultdict[str, list[float]] = defaultdict(list)
        roi: defaultdict[str, list[float]] = defaultdict(list)
        for r in recs:
            soft_o, pin_o, pin_c = r.get(f"x_{soft}_open"), r.get("x_pin_open"), r.get("x_pin")
            if not (soft_o and pin_o and pin_c):
                continue
            pe, pc, out = devig(pin_o), devig(pin_c), _outcome(r)
            for i in range(3):
                o = soft_o[i]
                if not (ODDS_LO <= o <= ODDS_HI) or not (VALUE_LO <= o * pe[i] - 1 <= VALUE_HI):
                    continue
                v = o * pe[i] - 1
                keys = ["alla", "topp-5" if r["league"] in TOP5 else "övriga ligor",
                        f"odds {'<2' if o < 2 else '2-3' if o < 3 else '3-6'}",
                        f"värde {'2-4' if v < .04 else '4-7' if v < .07 else '7-10'} %",
                        f"utfall {'1' if i == 0 else 'X' if i == 1 else '2'}", f"säsong {r['season']}"]
                for k in keys:
                    clv[k].append(o * pc[i] - 1)
                    roi[k].append(o * (1 if out == i else 0) - 1)
        for k in sorted(clv, key=lambda k: (k != "alla", k)):
            print(f"  {k:16s} CLV {_fmt(clv[k])}   ROI {100 * sum(roi[k]) / len(roi[k]):+6.1f} %")


def _ll(p: tuple[float, ...], out: int) -> float:
    return -math.log(max(p[out], 1e-9))


def part2(recs: list[dict]) -> None:
    print("\n=== DEL 2: modellens roll mot Pinnacles TIDIGA pris (1X2) ===")
    valid = [x for x in walk_forward(recs, *VALID, params=CHOSEN) if x.rec.get("x_pin_open")]
    ws = [i / 20 for i in range(0, 11)]
    best_w, best = 0.0, float("inf")
    for w in ws:
        s = sum(_ll(tuple(_blend(devig(x.rec["x_pin_open"]), x.p_x, 1 - w)), _outcome(x.rec)) for x in valid)
        if s < best:
            best, best_w = s, w
    print(f"  valideringen 2022-23 (n={len(valid)}): bästa modellvikt mot tidig Pinnacle = {best_w:.2f}")
    test = [x for x in walk_forward(recs, *TEST, params=CHOSEN) if x.rec.get("x_pin_open")]
    d = []
    for x in test:
        e = devig(x.rec["x_pin_open"])
        b = tuple(_blend(e, x.p_x, 1 - best_w))
        d.append(_ll(e, _outcome(x.rec)) - _ll(b, _outcome(x.rec)))
    print(f"  test (n={len(test)}) log-loss mot UTFALLET, fördel blandning(modellvikt {best_w:.2f}) mot enbart tidig "
          f"Pinnacle (log-loss-enheter): {sum(d) / len(d):+.5f}" + ("  (vikt 0 = modellen används inte)" if best_w == 0 else ""))
    both = [x for x in test if x.rec.get("x_pin")]
    d, d_w = [], []
    for x in both:
        e, c = devig(x.rec["x_pin_open"]), devig(x.rec["x_pin"])
        b = tuple(_blend(e, x.p_x, 1 - best_w))
        d.append(sum(c[i] * (math.log(c[i]) - math.log(max(e[i], 1e-9))) for i in range(3))
                 - sum(c[i] * (math.log(c[i]) - math.log(max(b[i], 1e-9))) for i in range(3)))
    print(f"  test (n={len(both)}) KL-fördel mot STÄNGNINGEN (blandning över tidig Pinnacle): {sum(d) / len(d):+.5f}")
    mv = [sum(abs(devig(x.rec['x_pin'])[i] - devig(x.rec['x_pin_open'])[i]) for i in range(3)) / 2 for x in both]
    print(f"  Pinnacles genomsnittliga rörelse öppning->stängning: {100 * sum(mv) / len(mv):.2f} procentenheter (n={len(mv)})")


def main() -> None:
    recs = load()
    print(f"{len(recs)} matcher; med tidigt Pinnacle-pris: {sum(1 for r in recs if r.get('x_pin_open'))}; "
          f"med Max-pris: {sum(1 for r in recs if r.get('x_max_open'))}")
    part1(recs)
    part2(recs)


if __name__ == "__main__":
    main()
