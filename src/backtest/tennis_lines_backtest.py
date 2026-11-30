"""Walk-forward-validering av tennisens HANDIKAPP- och TOTALMODELL (src/models/tennis_lines.py) mot
riktiga Sackmann-resultat (2026-11-30). Tennis-touren är i lågsäsong vid bygget, så modellen har
aldrig mött riktiga matcher - det här testet gör att den inte startar blint i januari (NBA-modellen
visade sig felkalibrerad först mot riktig data).

Samma walk-forward som src/backtest/backtester.py (ingen framtidsläcka): Elo och SPW/RPW-statistik
för varje testmatch bygger ENDAST på matcher före turneringens startdatum. Statistiken räknas en gång
per turneringsvecka (alla matcher i en turnering har samma brytdatum) - identiskt resultat, ~10x
snabbare. A/B tilldelas oberoende av vinnaren (lägre player_id = A), som i backtester.py.

Mått, mot verkliga slutresultat (games, tiebreak-set = 7-6; avbrutna matcher utesluts):
  * total games: bias och RMSE för förväntat värde, andel utfall inom modellens 50 %-intervall
    (ska vara ~50 % om spridningen är rätt), log-loss för P(över) vid "bookmakerlinjen"
    (modellens median + 0.5 - en marknadslik halvlinje nära 50/50) mot en 50/50-gissning;
  * game handicap för A vid motsvarande linje: samma mått;
  * kalibrering i hinkar för P(över)/P(täcker).

    python -m src.backtest.tennis_lines_backtest --tour atp --n-matches 1500
"""
from __future__ import annotations

import argparse
import logging
import math
import os
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Optional

import pandas as pd

from src.backtest.backtester import STAT_WINDOW_DAYS, _build_player_inputs
from src.data_fetchers.tennis_biometrics_loader import (
    SURFACES, EloState, _player_static, compute_player_stats, load_sackmann, parse_sackmann_score,
)
from src.models.tennis_lines import TennisLineModel, build_tennis_line_model
from src.models.tennis_model import predict_tennis_match
from src.utils.net_utils import FetchText, http_get_text

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MatchInput:
    """Det modellen behöver för att räkna om fördelningen med en annan dagsform (form_sd)."""
    p_serve_a: float
    p_serve_b: float
    best_of: int
    target_prob_a: float
    actual_total: int
    actual_margin_a: int


@dataclass(frozen=True)
class LineRecord:
    best_of: int
    exp_total: float
    actual_total: int
    total_line: float
    p_over: float          # P(över total_line), villkorad (halvlinje -> ingen push)
    in_iqr: bool           # faktisk total inom modellens 25-75 %-intervall
    exp_margin_a: float
    actual_margin_a: int
    hcp_line_a: float
    p_cover_a: float
    nll_total: float = 0.0     # -log P(exakt faktisk total) - linjeoberoende, strikt korrekt mått
    nll_margin: float = 0.0    # -log P(exakt faktisk games-marginal för A)


def _quantile(model: TennisLineModel, q: float) -> int:
    totals: dict[int, float] = {}
    for (ga, gb, _), p in model.distribution.items():
        totals[ga + gb] = totals.get(ga + gb, 0.0) + p
    acc = 0.0
    for t in sorted(totals):
        acc += totals[t]
        if acc >= q:
            return t
    return max(totals)


def _margin_median_a(model: TennisLineModel) -> int:
    margins: dict[int, float] = {}
    for (ga, gb, _), p in model.distribution.items():
        margins[ga - gb] = margins.get(ga - gb, 0.0) + p
    acc = 0.0
    for m in sorted(margins):
        acc += margins[m]
        if acc >= 0.5:
            return m
    return max(margins)


def _record(model: TennisLineModel, best_of: int, actual_total: int, actual_margin_a: int) -> LineRecord:
    median_total = _quantile(model, 0.5)
    total_line = median_total + 0.5
    lo, hi = _quantile(model, 0.25), _quantile(model, 0.75)
    hcp_line = -(_margin_median_a(model) + 0.5)       # A täcker om marginal + linje > 0
    p_t = sum(p for (ga, gb, _), p in model.distribution.items() if ga + gb == actual_total)
    p_m = sum(p for (ga, gb, _), p in model.distribution.items() if ga - gb == actual_margin_a)
    return LineRecord(
        best_of=best_of, exp_total=model.expected_total_games, actual_total=actual_total,
        total_line=total_line, p_over=model.total_probs("over", total_line)[0],
        in_iqr=lo <= actual_total <= hi,
        exp_margin_a=model.expected_game_margin_a, actual_margin_a=actual_margin_a,
        hcp_line_a=hcp_line, p_cover_a=model.handicap_probs("a", hcp_line)[0],
        nll_total=-math.log(max(p_t, 1e-9)), nll_margin=-math.log(max(p_m, 1e-9)),
    )


def _one(args: tuple) -> LineRecord:
    m, _unused, form_sd = args
    return _record(build_tennis_line_model(m.p_serve_a, m.p_serve_b, m.best_of, m.target_prob_a, form_sd),
                   m.best_of, m.actual_total, m.actual_margin_a)


def records_for(inputs: list[MatchInput], _reserved: float = 0.0, form_sd: float = 0.0,
                workers: int = 1) -> list[LineRecord]:
    jobs = [(m, 0.0, form_sd) for m in inputs]
    if workers <= 1:
        return [_one(j) for j in jobs]
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_one, jobs, chunksize=8))


def fit_form_sd(inputs: list[MatchInput], lo: float = 0.0, hi: float = 0.15, iters: int = 9, workers: int = 1) -> float:
    """Bisektion på dagsformens spridning så att modellens snitt av förväntade games = faktiskt snitt.
    Mer dagsform -> mer ensidiga matcher -> färre games, monotont (verifierat i testerna)."""
    target = sum(m.actual_total for m in inputs) / len(inputs)
    for _ in range(iters):
        mid = (lo + hi) / 2
        mean_exp = sum(r.exp_total for r in records_for(inputs, 0.0, mid, workers)) / len(inputs)
        lo, hi = (mid, hi) if mean_exp > target else (lo, mid)
    return (lo + hi) / 2


def collect(tour: str, n_matches: int = 1500, seasons_back: int = 8, fetch_text: FetchText = http_get_text,
            now: Optional[datetime] = None) -> list[MatchInput]:
    now = now or datetime.now(timezone.utc)
    players, matches = load_sackmann(tour, fetch_text, seasons_back=seasons_back, now=now)
    static = _player_static(players, tour)
    test_start = max(0, len(matches) - n_matches)
    state = EloState()
    stats_by_date: dict[pd.Timestamp, pd.DataFrame] = {}
    inputs: list[MatchInput] = []
    for idx, row in matches.iterrows():
        w_pid, l_pid = row["winner_pid"], row["loser_pid"]
        surface_raw = row["surface"] if isinstance(row["surface"], str) else None
        if idx >= test_start:
            surface = SURFACES.get(surface_raw or "")
            parsed = parse_sackmann_score(row.get("score"))
            if surface is not None and parsed is not None and row["best_of"] in (3, 5):
                td = row["tourney_date"]
                if td not in stats_by_date:
                    window = matches[(matches["tourney_date"] < td)
                                     & (matches["tourney_date"] >= td - pd.Timedelta(days=STAT_WINDOW_DAYS))]
                    stats_by_date[td] = compute_player_stats(window, window_days=STAT_WINDOW_DAYS) if len(window) else pd.DataFrame()
                stats = stats_by_date[td]
                a_pid, b_pid = (w_pid, l_pid) if w_pid < l_pid else (l_pid, w_pid)
                elo_field = f"elo_{surface}"
                pa = replace(_build_player_inputs(stats.loc[a_pid] if a_pid in stats.index else None, static.get(a_pid, {})),
                             **{elo_field: state.surface[surface].get(a_pid)})
                pb = replace(_build_player_inputs(stats.loc[b_pid] if b_pid in stats.index else None, static.get(b_pid, {})),
                             **{elo_field: state.surface[surface].get(b_pid)})
                result = predict_tennis_match(pa, pb, tour.upper(), surface, int(row["best_of"]),
                                              td.to_pydatetime().replace(tzinfo=timezone.utc))
                if result.status == "OK":
                    wg, lg, _ = parsed
                    a_won = a_pid == w_pid
                    inputs.append(MatchInput(result.p_serve_a, result.p_serve_b, int(row["best_of"]),
                                             result.model_prob_a, wg + lg, (wg - lg) if a_won else (lg - wg)))
        state.update(w_pid, l_pid, surface_raw)
    return inputs


def run(tour: str, n_matches: int = 1500, **kw) -> list[LineRecord]:
    return records_for(collect(tour, n_matches, **kw), 0.0)


def _ll(p: float, y: bool) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return -math.log(p if y else 1 - p)


def summarize(records: list[LineRecord]) -> dict:
    n = len(records)
    if not n:
        return {"n": 0}
    over = [r.actual_total > r.total_line for r in records]
    cover = [r.actual_margin_a + r.hcp_line_a > 0 for r in records]
    t_err = [r.actual_total - r.exp_total for r in records]
    m_err = [r.actual_margin_a - r.exp_margin_a for r in records]

    def bins(ps: list[float], ys: list[bool]) -> list[tuple[str, int, float, float]]:
        out = []
        for lo, hi in ((0, .4), (.4, .47), (.47, .53), (.53, .6), (.6, 1.01)):
            idx = [i for i, p in enumerate(ps) if lo <= p < hi]
            if idx:
                out.append((f"{lo:.2f}-{min(hi, 1):.2f}", len(idx), sum(ps[i] for i in idx) / len(idx),
                            sum(ys[i] for i in idx) / len(idx)))
        return out

    return {
        "n": n,
        "total_bias": sum(t_err) / n, "total_rmse": math.sqrt(sum(e * e for e in t_err) / n),
        "iqr_coverage": sum(r.in_iqr for r in records) / n,
        "over_rate": sum(over) / n,
        "over_logloss_model": sum(_ll(r.p_over, y) for r, y in zip(records, over)) / n,
        "over_logloss_coin": math.log(2),
        "margin_bias": sum(m_err) / n, "margin_rmse": math.sqrt(sum(e * e for e in m_err) / n),
        "cover_rate": sum(cover) / n,
        "cover_logloss_model": sum(_ll(r.p_cover_a, y) for r, y in zip(records, cover)) / n,
        "nll_total": sum(r.nll_total for r in records) / n,
        "nll_margin": sum(r.nll_margin for r in records) / n,
        "over_calibration": bins([r.p_over for r in records], over),
        "cover_calibration": bins([r.p_cover_a for r in records], cover),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tour", choices=["atp", "wta"], default="atp")
    ap.add_argument("--n-matches", type=int, default=1500)
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    inputs = collect(args.tour, args.n_matches)
    half = len(inputs) // 2                       # kronologiskt: skatta på äldre halvan, testa på nyare
    train, test = inputs[:half], inputs[half:]
    workers = max(1, (os.cpu_count() or 2) - 1)
    form = fit_form_sd(train, workers=workers)
    print(f"{args.tour.upper()}: {len(inputs)} matcher | skattad dagsform form_sd (äldre halvan) {form:.4f}")
    for label, recs in (("TEST utan dagsform", records_for(test, workers=workers)),
                        (f"TEST med dagsform {form:.4f}", records_for(test, 0.0, form, workers))):
        s = summarize(recs)
        print(f"  {label}: n={s['n']}")
        for k in ("total_bias", "total_rmse", "nll_total", "nll_margin", "iqr_coverage", "over_rate",
                  "over_logloss_model", "margin_bias", "cover_rate", "cover_logloss_model"):
            print(f"    {k:22} {s[k]:.4f}")
        print("    over_calibration: " + "  ".join(f"[{b} n={n} modell {m:.2f} utfall {a:.2f}]" for b, n, m, a in s["over_calibration"]))


if __name__ == "__main__":
    main()
