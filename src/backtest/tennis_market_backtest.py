"""TENNISSTEG 1 (2026-12-01): dagens tennismodell (src/models/tennis_model.py, oförändrad) MOT MARKNADEN.

Walk-forward på Sackmanns matcher (samma källa och samma beräkningar som produktionen): Elo uppdateras
match för match, serve/retur-statistiken (compute_player_stats, 730 dagar) räknas EN gång per
turneringsstart på matcher som startade FÖRE turneringen - ingen framtida data. Trötthet ingår inte
(Sackmann har bara turneringens startdatum). Varje match kopplas till tennis-data.co.uk (src/data_fetchers/
tennis_odds.py) via (efternamn, initial) för vinnare OCH förlorare inom turneringens datum - bara
entydiga träffar används. Avbrutna matcher (Comment != Completed) räknas inte: BettMoto voidar dem.

Resultatet sparas som JSON (data/raw/tennis_bt_<tur>.json) så att steg 2 kan jämföra nya modeller mot
exakt samma matcher och odds.
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from src.backtest.backtester import STAT_WINDOW_DAYS, _build_player_inputs
from src.data_fetchers.tennis_biometrics_loader import SURFACES, EloState, _player_static, compute_player_stats, load_sackmann
from src.data_fetchers.tennis_odds import load_year, sackmann_keys, td_key
from src.models.tennis_model import predict_tennis_match
from src.utils.net_utils import http_get_text

log = logging.getLogger(__name__)
OUT = Path(__file__).resolve().parents[2] / "data" / "raw"


def _odds_index(tour: str, years: range) -> dict[tuple, list[dict]]:
    idx: dict[tuple, list[dict]] = {}
    for y in years:
        try:
            rows = load_year(tour, y)
        except Exception as ex:   # ett år som saknas stoppar inte resten
            log.warning("tennis-data %s %d: %s", tour, y, ex)
            continue
        for r in rows:
            wk, lk = td_key(r["winner"]), td_key(r["loser"])
            if wk and lk:
                idx.setdefault((wk, lk), []).append(r)
    return idx


def _find_odds(idx: dict, w_name: str, l_name: str, start: pd.Timestamp) -> Optional[dict]:
    lo, hi = (start - timedelta(days=3)).date().isoformat(), (start + timedelta(days=21)).date().isoformat()
    hits = []
    for wk in sackmann_keys(w_name):
        for lk in sackmann_keys(l_name):
            hits += [r for r in idx.get((wk, lk), []) if lo <= r["date"] <= hi]
    uniq = {id(r): r for r in hits}
    return next(iter(uniq.values())) if len(uniq) == 1 else None


def run(tour: str, test_from: str = "2016-01-01", test_to: str = "2026-01-01", history_from_year: int = 2012) -> dict:
    now = datetime(int(test_to[:4]), 1, 1, tzinfo=timezone.utc)
    players, matches = load_sackmann(tour, http_get_text, seasons_back=now.year - history_from_year, now=now)
    static = _player_static(players, tour)
    idx = _odds_index(tour, range(int(test_from[:4]), int(test_to[:4]) + 1))
    state = EloState()
    stats_cache: dict = {}
    out, counts = [], {"matches": 0, "no_odds_match": 0, "not_completed": 0, "insufficient": 0, "surface": 0}
    for _, row in matches.iterrows():
        w_pid, l_pid = row["winner_pid"], row["loser_pid"]
        surface_raw = row["surface"] if isinstance(row["surface"], str) else None
        d = row["tourney_date"]
        if test_from <= d.date().isoformat() < test_to:
            counts["matches"] += 1
            surface = SURFACES.get(surface_raw or "")
            odds = _find_odds(idx, str(row.get("winner_name") or ""), str(row.get("loser_name") or ""), d)
            if odds is None:
                counts["no_odds_match"] += 1
            elif odds["comment"] != "Completed":
                counts["not_completed"] += 1
            elif surface is None or row["best_of"] not in (3, 5):
                counts["surface"] += 1
            else:
                if d not in stats_cache:
                    window = matches[(matches["tourney_date"] < d) & (matches["tourney_date"] >= d - pd.Timedelta(days=STAT_WINDOW_DAYS))]
                    stats_cache.clear()
                    stats_cache[d] = compute_player_stats(window, window_days=STAT_WINDOW_DAYS) if len(window) else pd.DataFrame()
                stats = stats_cache[d]
                ef = f"elo_{surface}"
                pw = replace(_build_player_inputs(stats.loc[w_pid] if w_pid in stats.index else None, static.get(w_pid, {})),
                             **{ef: state.surface[surface].get(w_pid)})
                pl = replace(_build_player_inputs(stats.loc[l_pid] if l_pid in stats.index else None, static.get(l_pid, {})),
                             **{ef: state.surface[surface].get(l_pid)})
                res = predict_tennis_match(pw, pl, tour.upper(), surface, int(row["best_of"]),
                                           d.to_pydatetime().replace(tzinfo=timezone.utc))
                if res.status != "OK":
                    counts["insufficient"] += 1
                else:
                    out.append({"date": odds["date"], "tour": tour, "surface": surface, "level": odds["level"],
                                "round": odds["round"], "best_of": int(row["best_of"]), "court": odds["court"],
                                "winner": odds["winner"], "loser": odds["loser"], "wrank": odds["wrank"], "lrank": odds["lrank"],
                                "p_model": res.model_prob_a, "p_elo": res.elo_prob_a, "p_markov": res.markov_prob_a,
                                "psw": odds["psw"], "psl": odds["psl"], "avgw": odds["avgw"], "avgl": odds["avgl"],
                                "maxw": odds["maxw"], "maxl": odds["maxl"], "sets": odds["sets"],
                                "w_pid": w_pid, "l_pid": l_pid})
        state.update(w_pid, l_pid, surface_raw)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"tennis_bt_{tour}.json").write_text(json.dumps({"counts": counts, "rows": out}), encoding="utf-8")
    return {"counts": counts, "rows": out}


# ---------------------------------------------------------------- utvärdering
def devig2(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if not a or not b:
        return None
    ia, ib = 1 / a, 1 / b
    return ia / (ia + ib)


def evaluate(rows: list[dict], key: str = "p_model", w: float = 1.0) -> dict:
    """log-loss (vinnarens sannolikhet) mot Pinnacle och snittet, parad skillnad (positivt = modellen bättre)."""
    def blend(pm, pk):
        a = max(pm, 1e-9) ** w * max(pk, 1e-9) ** (1 - w)
        b = max(1 - pm, 1e-9) ** w * max(1 - pk, 1e-9) ** (1 - w)
        return a / (a + b)
    res = {}
    for src, (ka, kb) in (("pin", ("psw", "psl")), ("avg", ("avgw", "avgl"))):
        d, llm, llk = [], 0.0, 0.0
        for r in rows:
            pk = devig2(r[ka], r[kb])
            if pk is None:
                continue
            pm = blend(r[key], pk)
            a, b = -math.log(max(pm, 1e-9)), -math.log(max(pk, 1e-9))
            d.append(b - a)
            llm += a
            llk += b
        n = len(d)
        if n < 2:
            res[src] = {"n": n}
            continue
        m = sum(d) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in d) / (n - 1))
        res[src] = {"n": n, "edge": m, "se": sd / math.sqrt(n), "ll_model": llm / n, "ll_market": llk / n}
    return res


def best_blend(rows: list[dict], key: str = "p_model") -> float:
    return max((i / 20 for i in range(21)), key=lambda w: evaluate(rows, key, w).get("pin", {}).get("edge", -1))


def bet_sim(rows: list[dict], key: str = "p_model", w: float = 1.0, lo: float = 3.2, hi: float = 11.0,
            price: str = "avg") -> dict:
    """Platta spel (1 enhet) på båda sidor där edge mot `price` (avg/max) ligger i fönstret; ROI och värde mot
    Pinnacles deviggade stängning (positivt = vi hade bättre pris än den skarpa marknaden)."""
    pnl, ev = [], []
    for r in rows:
        pk = devig2(r["psw"], r["psl"]) or devig2(r["avgw"], r["avgl"])
        if pk is None:
            continue
        pm_w = r[key] if w >= 1 else (lambda a, b: a / (a + b))(r[key] ** w * pk ** (1 - w), (1 - r[key]) ** w * (1 - pk) ** (1 - w))
        pin = devig2(r["psw"], r["psl"])
        for won, p, odds, ppin in ((True, pm_w, r[f"{price}w"], pin), (False, 1 - pm_w, r[f"{price}l"], None if pin is None else 1 - pin)):
            if not odds:
                continue
            edge = (p * odds - 1) * 100
            if lo <= edge <= hi:
                pnl.append(odds - 1 if won else -1.0)
                if ppin is not None:
                    ev.append(odds * ppin - 1)
    n = len(pnl)
    if not n:
        return {"n": 0}
    m = sum(pnl) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in pnl) / max(n - 1, 1))
    return {"n": n, "roi_pct": m * 100, "se_pct": sd / math.sqrt(n) * 100,
            "ev_pin_pct": (sum(ev) / len(ev) * 100) if ev else None, "n_pin": len(ev)}
