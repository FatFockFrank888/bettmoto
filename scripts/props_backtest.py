"""Walk-forward-rapport för NBA-propsmodellen (src/props/nba_model.py).

    python -X utf8 scripts/props_backtest.py            # utvärdera DEFAULT_PARAMS på testdelen
    python -X utf8 scripts/props_backtest.py --fit      # skatta om alla hyperparametrar på
                                                        # träningsdelen först (och skriv ut dem)
    python -X utf8 scripts/props_backtest.py --on train # rapportera på träningsdelen i stället
    python -X utf8 scripts/props_backtest.py --teammates          # lagkamraters frånvaro: modellen
                                                        # med/utan teammate_adjustment på frånvaromatcherna
    python -X utf8 scripts/props_backtest.py --teammates --fit-teammates  # skatta TeammateParams på
                                                        # träningsdelen först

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


def _tm_report(summary: dict, title: str, show_calib: bool) -> None:
    print(f"\n=== {title} ===")
    if "minutes" in summary:
        m = summary["minutes"]
        print(f"Minuter (CRPS, lägre = bättre): n {m['n']}, utan justering {m['base']:.4f}, med {m['adj']:.4f}, "
              f"skillnad {m['d']:+.4f} +- {m['se']:.4f} ({m['d'] / m['se']:+.1f} SE); snitt minutändring "
              f"{m['mean_delta']:+.2f}")
    print(f"{'marknad':6} {'n':>6} {'dagar':>5} | {'LL utan':>8} {'LL med':>8} {'dLL':>8} {'SE':>7} {'z':>5} | "
          f"{'Br utan':>8} {'Br med':>8} {'dBr':>8} {'SE':>7}")
    for mk, r in summary.items():
        if mk == "minutes":
            continue
        print(f"{mk:6} {r['n']:6d} {r['n_days']:5d} | {r['base']['logloss']:8.4f} {r['adj']['logloss']:8.4f} "
              f"{r['d_logloss']:+8.4f} {r['se_logloss']:7.4f} {r['d_logloss'] / r['se_logloss']:+5.1f} | "
              f"{r['base']['brier']:8.4f} {r['adj']['brier']:8.4f} {r['d_brier']:+8.4f} {r['se_brier']:7.4f}")
    if show_calib:
        print("\nPIT (perfekt: cov80 0.80, low10/high10 0.10) och kalibrering, utan -> med justering:")
        for mk, r in summary.items():
            if "pit" not in r:
                continue
            a, b = r["pit"]["base"], r["pit"]["adj"]
            print(f"  {mk:5} cov80 {a['cov80']:.3f} -> {b['cov80']:.3f}  low10 {a['low10']:.3f} -> {b['low10']:.3f}  "
                  f"high10 {a['high10']:.3f} -> {b['high10']:.3f}  chi2 {a['chi2']:.1f} -> {b['chi2']:.1f}")
            for m in ("base", "adj"):
                print(f"        {m:4} {_calib_line(r['calibration'][m])}")


def teammates_main(args, players: dict, train: list, test: list, priors) -> None:
    params = M.DEFAULT_PARAMS
    absences = B.absence_index(players)
    if args.fit_teammates:
        print("\nSkattar TeammateParams på träningsdelen ...")
        params, _ = B.fit_teammate_params(players, train, priors, params, absences)
        print(f"\nSkattade TeammateParams:\n{params.teammate}")
    targets = test if args.on == "test" else train
    ab_t = [t for t in targets if absences.get((t.pid, t.game.game_id))]
    other = [t for t in targets if not absences.get((t.pid, t.game.game_id))]
    print(f"\n{args.on.upper()}: {len(ab_t)} frånvaromål (minst en rotationslagkamrat >= {B.ROTATION_MIN:g} min "
          f"saknas), {len(other)} övriga")
    ev = B.evaluate_teammates(players, ab_t, priors, params, absences)
    n_q = sum(ev.crps_quant)
    print(f"Utvärderade: {len(ev.crps_day)} ({n_q} kvantifierade, {len(ev.crps_day) - n_q} ej kvantifierade)")
    _tm_report(B.summarize_teammates(ev, (0,)), f"{args.on.upper()} frånvaromål: linje = floor(median L10) + 0.5", True)
    _tm_report(B.summarize_teammates(ev, (-2, -1, 1, 2)), f"{args.on.upper()} frånvaromål: linjer +-1 och +-2", False)
    for flag, lab in ((True, "kvantifierade"), (False, "ej kvantifierade")):
        _tm_report(B.summarize_teammates(ev, (0,), only=flag), f"{args.on.upper()} frånvaromål, bara {lab}", False)
    # Övriga mål: ingen frånvaro -> anroparen skickar ingen justering (None). Kontroll att även en
    # neutral justering (inga frånvarande) ger EXAKT samma sannolikheter som None.
    max_diff, n_chk = 0.0, 0
    for t in other:
        hist = players[t.pid]["games"][:t.idx]
        pri = priors.get(t.day, params)
        if pri is None:
            continue
        a = M.project_player(hist, t.ctx, pri, params)
        if a is None:
            continue
        b = M.project_player(hist, t.ctx, pri, params,
                             adjustment=M.teammate_adjustment(hist, {}, t.ctx.as_of, params, team_id=t.ctx.team_id))
        n_chk += 1
        for mk in M.MARKETS:
            ln = B.base_line(hist, mk)
            max_diff = max(max_diff, abs(a.p_over(mk, ln) - b.p_over(mk, ln)))
    print(f"\nÖvriga mål: {n_chk} kontrollerade, största skillnad i P(över) None mot neutral justering = {max_diff:.1e} "
          f"(modellen är oförändrad där - samma siffror som standardrapporten för dessa mål)")
    print(f"\nModellversion {M.MODEL_VERSION}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit", action="store_true", help="skatta om hyperparametrarna på träningsdelen")
    ap.add_argument("--on", choices=("test", "train"), default="test")
    ap.add_argument("--max-fetches", type=int, default=B.MAX_FETCHES)
    ap.add_argument("--teammates", action="store_true", help="utvärdera lagkamraters frånvaro (teammate_adjustment)")
    ap.add_argument("--fit-teammates", action="store_true", help="skatta TeammateParams på träningsdelen först")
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
    if args.teammates:
        teammates_main(args, players, train, test, priors)
        return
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
