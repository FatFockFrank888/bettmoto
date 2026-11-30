"""Backtester (FAS 5): kör tennis_model.py mot de senaste N historiska matcherna (Sackmann-CSV,
samma källa som Fas 2) i en WALK-FORWARD-simulering - Elo och SPW/RPW/matchup-statistik för varje
testmatch beräknas ENDAST från matcher som skedde FÖRE den matchen (ingen framtida data läcker in).

Mål enligt CLAUDE.md/master-specen: Brier Score < 0.21. Log Loss, kalibreringskurva och simulerad
ROI beräknas också, men "simulerad ROI" är MEDVETET en proxy: vi har ingen gratis källa till riktiga
historiska bookmaker-odds, så vi använder modellens egen underlags-Elo-sannolikhet som "marknadens"
baslinje (odds = 1/elo_prob) och mäter om den fullständiga modellen (serve/return/biometri)
hittar edge mot den enklare baslinjen. Detta mäter INTE verklig förväntad ROI mot riktiga
bookmaker-odds - det är uttryckligen dokumenterat här, inte gissat som ett riktigt resultat.
OBS (rättat efter kontrollpass 2026-11-30): trötthetsjusteringen (minutes_played_7d/last_match_*)
är INTE med i backtesten - _build_player_inputs skickar bara statisk/fönstrad spelardata, ingen
"senaste match"-data finns i den historiska Sackmann-datan på det granulära sätt Fas 2 bygger i
produktion. Brier/LogLoss/ROI här mäter alltså Markov+Elo+biometri-delen av modellen, inte
trötthetsfaktorn.

Utfallet (vem som "A"/"B" är per match) tilldelas OBEROENDE av vem som faktiskt vann (lägre player_id
blir alltid "A") - annars blir Brier/LogLoss matematiskt korrekta men kalibreringskurvan degenererad
(varje hink skulle visa 100% facit om "A" alltid vore den historiska vinnaren).

PRESTANDA: varje testmatch räknar om fönstrad SPW/RPW/matchup-statistik från grunden (samma
compute_player_stats som i produktion, ~2s per anrop empiriskt uppmätt). 1000 matcher tar därför
grovt 20-40 minuter att köra - acceptabelt för ett fristående rapportverktyg (körs inte i den
schemalagda drift-pipelinen i Fas 7), men inget att vänta sig som en snabb kommandorad. Sänk
--n-matches för en snabbare indikativ körning.
"""
from __future__ import annotations

import argparse
import logging
import math
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Optional

import pandas as pd

from src.data_fetchers.tennis_biometrics_loader import (
    SURFACES, _player_static, compute_player_stats, load_sackmann, EloState,
)
from src.models.tennis_model import TennisPlayerInputs, predict_tennis_match
from src.utils.math_utils import calculate_stealth_kelly
from src.utils.net_utils import FetchText, http_get_text

log = logging.getLogger(__name__)

BRIER_TARGET = 0.21
STAT_WINDOW_DAYS = 730   # samma fönster som Fas 2:s compute_player_stats använder i produktion
DEFAULT_N_MATCHES = 1000
DEFAULT_SEASONS_BACK = 8   # mer "inkörningshistorik" än produktionens 5, så fler testmatcher har underlag


@dataclass(frozen=True)
class BacktestRecord:
    date: datetime
    surface: str
    best_of: int
    p_model_a: float          # modellens (Fas 3, fullt blandad) sannolikhet att A vinner
    p_elo_proxy_a: float      # ren underlags-Elo-sannolikhet - proxy-"marknad" (se moduldocstring)
    outcome_a: int             # 1 om A faktiskt vann, annars 0


@dataclass(frozen=True)
class CalibrationBin:
    bucket_low: float
    bucket_high: float
    n: int
    mean_predicted: float
    actual_rate: float


@dataclass
class BacktestReport:
    tour: str
    n_requested: int
    n_evaluated: int
    n_skipped_insufficient_data: int
    n_skipped_unknown_surface: int
    brier_score: float
    log_loss: float
    meets_brier_target: bool
    calibration: list[CalibrationBin]
    roi: dict


def brier_score(probs: list[float], outcomes: list[int]) -> float:
    if not probs:
        raise ValueError("Tom lista - inget att beräkna Brier Score på.")
    return sum((p - o) ** 2 for p, o in zip(probs, outcomes)) / len(probs)


def log_loss_score(probs: list[float], outcomes: list[int], eps: float = 1e-15) -> float:
    if not probs:
        raise ValueError("Tom lista - inget att beräkna Log Loss på.")
    total = 0.0
    for p, o in zip(probs, outcomes):
        p_clipped = min(max(p, eps), 1.0 - eps)
        total += -(o * math.log(p_clipped) + (1 - o) * math.log(1.0 - p_clipped))
    return total / len(probs)


def calibration_curve(probs: list[float], outcomes: list[int], n_bins: int = 10) -> list[CalibrationBin]:
    """Delar [0,1] i n_bins lika breda hinkar. En hink utan observationer utelämnas (hittar inte på
    0% eller 50% för en hink vi inte har data om)."""
    bins: list[CalibrationBin] = []
    width = 1.0 / n_bins
    for i in range(n_bins):
        low, high = i * width, (i + 1) * width
        members = [(p, o) for p, o in zip(probs, outcomes) if (low <= p < high) or (i == n_bins - 1 and p == high)]
        if not members:
            continue
        ps, os = zip(*members)
        bins.append(CalibrationBin(bucket_low=low, bucket_high=high, n=len(members),
                                   mean_predicted=sum(ps) / len(ps), actual_rate=sum(os) / len(os)))
    return bins


def simulate_roi(records: list[BacktestRecord], bankroll_sek: float) -> dict:
    """Proxy-ROI: 'marknadsodds' = 1 / ren Elo-sannolikhet (ingen riktig oddsdata tillgänglig gratis,
    se moduldocstring). Satsar via stealth-Kelly (samma regler som i drift) närhelst den FULLA
    modellen hittar edge mot denna enklare Elo-baslinje. Mäter modellens EGET värde utöver Elo ensamt,
    INTE verklig ROI mot riktiga bookmakers."""
    total_staked = 0.0
    total_profit = 0.0
    n_bets = 0
    bankroll = bankroll_sek
    for r in records:
        if r.p_elo_proxy_a <= 0.0 or r.p_elo_proxy_a >= 1.0:
            continue
        proxy_odds = 1.0 / r.p_elo_proxy_a
        kelly = calculate_stealth_kelly(r.p_model_a, proxy_odds, bankroll)
        if kelly["status"] != "PASS":
            continue
        n_bets += 1
        total_staked += kelly["stake_sek"]
        if r.outcome_a == 1:
            total_profit += kelly["stake_sek"] * (proxy_odds - 1.0)
        else:
            total_profit -= kelly["stake_sek"]
    roi_pct = (total_profit / total_staked * 100.0) if total_staked > 0 else None
    return {
        "n_bets": n_bets, "total_staked_sek": total_staked, "total_profit_sek": total_profit,
        "roi_pct": roi_pct,
    }


def _build_player_inputs(stats_row: Optional[pd.Series], static_info: dict) -> TennisPlayerInputs:
    def g(name: str) -> Optional[float]:
        if stats_row is None:
            return None
        v = stats_row.get(name)
        return None if v is None or (isinstance(v, float) and pd.isna(v)) else float(v)

    return TennisPlayerInputs(
        spw_pct=g("spw_pct"), rpw_pct=g("rpw_pct"), overall_win_pct=g("overall_win_pct"),
        win_vs_lefty_pct=g("win_vs_lefty_pct"), win_vs_tall_pct=g("win_vs_tall_pct"),
        win_vs_short_pct=g("win_vs_short_pct"),
        hand=static_info.get("hand", "U"), height_cm=static_info.get("height_cm"),
    )


def run_backtest(
    tour: str, n_matches: int = DEFAULT_N_MATCHES, seasons_back: int = DEFAULT_SEASONS_BACK,
    fetch_text: FetchText = http_get_text, bankroll_sek: float = 10000.0,
    now: Optional[datetime] = None,
) -> BacktestReport:
    now = now or datetime.now(timezone.utc)
    players, matches = load_sackmann(tour, fetch_text, seasons_back=seasons_back, now=now)
    static = _player_static(players, tour)
    if len(matches) <= n_matches:
        raise RuntimeError(
            f"Otillräcklig historik: bara {len(matches)} matcher tillgängliga, begärde {n_matches} "
            f"testmatcher (höj seasons_back eller sänk n_matches)."
        )
    test_start = len(matches) - n_matches

    state = EloState()
    records: list[BacktestRecord] = []
    n_skipped_data = 0
    n_skipped_surface = 0

    for idx, row in matches.iterrows():
        w_pid, l_pid = row["winner_pid"], row["loser_pid"]
        surface_raw = row["surface"] if isinstance(row["surface"], str) else None
        if idx >= test_start:
            a_pid, b_pid = (w_pid, l_pid) if w_pid < l_pid else (l_pid, w_pid)
            a_is_winner = a_pid == w_pid
            surface = SURFACES.get(surface_raw or "")
            if surface is None or row["best_of"] not in (3, 5) or pd.isna(row["best_of"]):
                n_skipped_surface += 1
            else:
                cutoff = row["tourney_date"] - pd.Timedelta(days=STAT_WINDOW_DAYS)
                window = matches[(matches["tourney_date"] < row["tourney_date"]) & (matches["tourney_date"] >= cutoff)]
                stats = compute_player_stats(window, window_days=STAT_WINDOW_DAYS) if len(window) else pd.DataFrame()
                row_a = stats.loc[a_pid] if a_pid in stats.index else None
                row_b = stats.loc[b_pid] if b_pid in stats.index else None
                elo_field = f"elo_{surface}"
                player_a = replace(_build_player_inputs(row_a, static.get(a_pid, {})),
                                   **{elo_field: state.surface[surface].get(a_pid)})
                player_b = replace(_build_player_inputs(row_b, static.get(b_pid, {})),
                                   **{elo_field: state.surface[surface].get(b_pid)})
                match_time = row["tourney_date"].to_pydatetime().replace(tzinfo=timezone.utc)
                result = predict_tennis_match(player_a, player_b, tour.upper(), surface,
                                              int(row["best_of"]), match_time)
                if result.status != "OK":
                    n_skipped_data += 1
                else:
                    records.append(BacktestRecord(
                        date=match_time, surface=surface, best_of=int(row["best_of"]),
                        p_model_a=result.model_prob_a, p_elo_proxy_a=result.elo_prob_a,
                        outcome_a=1 if a_is_winner else 0,
                    ))
        state.update(w_pid, l_pid, surface_raw)

    if not records:
        raise RuntimeError("Inga testmatcher gick att utvärdera (otillräcklig data/okänt underlag för alla).")

    probs = [r.p_model_a for r in records]
    outcomes = [r.outcome_a for r in records]
    brier = brier_score(probs, outcomes)
    return BacktestReport(
        tour=tour.upper(), n_requested=n_matches, n_evaluated=len(records),
        n_skipped_insufficient_data=n_skipped_data, n_skipped_unknown_surface=n_skipped_surface,
        brier_score=brier, log_loss=log_loss_score(probs, outcomes),
        meets_brier_target=brier < BRIER_TARGET,
        calibration=calibration_curve(probs, outcomes), roi=simulate_roi(records, bankroll_sek),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtesta tennis_model.py mot historisk Sackmann-data")
    parser.add_argument("--tour", choices=["atp", "wta"], default="atp")
    parser.add_argument("--n-matches", type=int, default=DEFAULT_N_MATCHES)
    parser.add_argument("--seasons-back", type=int, default=DEFAULT_SEASONS_BACK)
    parser.add_argument("--bankroll", type=float, default=10000.0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    report = run_backtest(args.tour, n_matches=args.n_matches, seasons_back=args.seasons_back,
                          bankroll_sek=args.bankroll)
    print(f"\n=== Backtest {report.tour} ===")
    print(f"Begärda testmatcher: {report.n_requested}, utvärderade: {report.n_evaluated} "
         f"(hoppade över: {report.n_skipped_insufficient_data} otillr. data, "
         f"{report.n_skipped_unknown_surface} okänt underlag/best_of)")
    print(f"Brier Score: {report.brier_score:.4f} (mål < {BRIER_TARGET}) -> "
         f"{'UPPFYLLT' if report.meets_brier_target else 'EJ UPPFYLLT'}")
    print(f"Log Loss: {report.log_loss:.4f}")
    print("\nKalibrering (bucket | n | snitt-prediktion | faktisk andel):")
    for b in report.calibration:
        print(f"  [{b.bucket_low:.1f}-{b.bucket_high:.1f}) | n={b.n:4d} | "
             f"pred={b.mean_predicted:.3f} | faktisk={b.actual_rate:.3f}")
    print(f"\nSimulerad ROI (proxy mot ren Elo-baslinje, INTE riktiga bookmaker-odds):")
    print(f"  Antal spel: {report.roi['n_bets']}, satsat: {report.roi['total_staked_sek']:.0f} SEK, "
         f"vinst/förlust: {report.roi['total_profit_sek']:+.0f} SEK, "
         f"ROI: {report.roi['roi_pct']:.1f}%" if report.roi['roi_pct'] is not None else "  Inga spel gjordes.")


if __name__ == "__main__":
    main()
