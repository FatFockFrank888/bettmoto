"""Rapport för tennissteg 1: dagens modell mot Pinnacles stängning (kör src/backtest/tennis_market_backtest.run
först - resultatet ligger i data/raw/tennis_bt_<tur>.json).

    python scripts/tennis_market_report.py

Blandningsvikten väljs på 2016-2019 och prövas på 2020-2025. Segment med få matcher eller många
jämförelser ska läsas försiktigt (slumpfynd) - ett segment räknas som intressant först om det är
positivt mot Pinnacle med god marginal OCH håller i båda tidsperioderna.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.backtest.tennis_market_backtest import best_blend, bet_sim, devig2, evaluate  # noqa: E402

RAW = Path(__file__).resolve().parents[1] / "data" / "raw"


def _line(label: str, rows: list[dict], key: str = "p_model", w: float = 1.0) -> None:
    e = evaluate(rows, key, w).get("pin", {})
    if e.get("n", 0) < 30:
        return
    b = bet_sim(rows, key, w)
    bet = (f" | spel n={b['n']} ROI {b['roi_pct']:+.1f}% värde mot Pinnacle {b['ev_pin_pct']:+.1f}%"
           if b.get("n") and b.get("ev_pin_pct") is not None else "")
    print(f"  {label:28s} n={e['n']:5d}  modell {e['ll_model']:.4f}  Pinnacle {e['ll_market']:.4f}  "
          f"fördel {e['edge']:+.4f} ± {2 * e['se']:.4f}{bet}")


def _rank_gap(r: dict) -> str:
    a, b = r["wrank"] or 9999, r["lrank"] or 9999
    fav = min(a, b)
    return "topp 20 inblandad" if fav <= 20 else "topp 21-100" if fav <= 100 else "båda utanför topp 100"


def main() -> None:
    for tour in ("atp", "wta"):
        path = RAW / f"tennis_bt_{tour}.json"
        if not path.exists():
            print(f"{path} saknas - kör backtestet först")
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data["rows"]
        print(f"\n================ {tour.upper()}  ({data['counts']}, utvärderade {len(rows)})")
        early = [r for r in rows if r["date"] < "2020-01-01"]
        late = [r for r in rows if r["date"] >= "2020-01-01"]
        print("Hela perioden:")
        _line("modell (blandad)", rows)
        _line("bara Markov", rows, "p_markov")
        _line("bara Elo (underlag)", rows, "p_elo")
        w = best_blend(early)
        print(f"Blandningsvikt för modellen mot Pinnacle, vald på 2016-2019: {w}")
        _line(f"2020-25, blandning w={w}", late, w=w)
        _line("2020-25, ren modell", late)
        for name, fn in (("underlag", lambda r: r["surface"]), ("nivå", lambda r: r["level"]),
                         ("runda", lambda r: r["round"]), ("bäst av", lambda r: str(r["best_of"])),
                         ("ranking", _rank_gap), ("år", lambda r: r["date"][:4])):
            print(f"Per {name}:")
            for k in sorted({fn(r) for r in rows}):
                _line(str(k), [r for r in rows if fn(r) == k])
        diff = [abs(r["p_model"] - devig2(r["psw"], r["psl"])) for r in rows if devig2(r["psw"], r["psl"])]
        print(f"Snittavvikelse modell mot Pinnacle: {sum(diff) / len(diff) * 100:.1f} procentenheter per match")


if __name__ == "__main__":
    main()
