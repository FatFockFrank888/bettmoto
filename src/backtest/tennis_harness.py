"""TENNISSTEG 2 (2026-12-01): snabb testbädd för NYA tennismodeller mot EXAKT samma 37 470 matcher och
Pinnacle-odds som steg 1 (data/raw/tennis_bt_<tur>.json, src/backtest/tennis_market_backtest.py).

Modellerna uppdaterar sina betyg match för match (inget omräknande av 730-dagarsfönster) - en hel
jämförelse tar sekunder i stället för 20 minuter, så många varianter kan prövas. Historik: Sackmanns
tourmatcher + (ATP) Challenger/kval, (WTA) kval/ITF från HISTORY_FROM (inkörning före testet).
Prognosen för en testmatch görs FÖRE matchens uppdatering - ingen framtida data.

  EloModel   - Elo med K = a/(n+b)^c, eget betyg per underlag + totalt, blandning alpha, lägre nivåer
               med reducerat K, bäst-av-5-skalning (logit x beta5).
  PointModel - serve/retur-betyg per spelare (totalt + per underlag) korrigerade för motståndet: online
               logistisk regression på servepoäng (P(server vinner poäng) = sigmoid(mu + s_i - r_j)),
               matchprognos via den exakta Markovkedjan (tennis_model).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from src.data_fetchers.tennis_biometrics_loader import SURFACES, fetch_sackmann_csv, prepare_matches
from src.models.tennis_model import markov_match_win_probability
from src.utils.net_utils import http_get_text

RAW = Path(__file__).resolve().parents[2] / "data" / "raw"
HISTORY_FROM = 2008
LOWER_FILES = {"atp": "atp_matches_qual_chall_{y}.csv", "wta": "wta_matches_qual_itf_{y}.csv"}


def load_history(tour: str, last_year: int = 2026, lower: bool = True) -> pd.DataFrame:
    frames = []
    for y in range(HISTORY_FROM, last_year + 1):
        for fname, is_tour in ((f"{tour}_matches_{y}.csv", True), (LOWER_FILES[tour].format(y=y), False)):
            if not is_tour and not lower:
                continue
            df = fetch_sackmann_csv(tour, fname, http_get_text)
            if df is not None:
                df = df.copy()
                df["is_tour"] = is_tour
                frames.append(df)
    m = prepare_matches(pd.concat(frames, ignore_index=True), tour)
    return m.sort_values(["tourney_date", "is_tour", "match_num"], kind="stable").reset_index(drop=True)


def eval_rows(tour: str) -> list[dict]:
    return json.loads((RAW / f"tennis_bt_{tour}.json").read_text(encoding="utf-8"))["rows"]


def _sig(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


@dataclass
class EloModel:
    k_a: float = 250.0
    k_b: float = 5.0
    k_c: float = 0.4
    alpha: float = 0.5                  # vikt för underlagsbetyget (0 = bara totalt)
    k_lower: float = 1.0                # K-multiplikator för Challenger/kval/ITF
    beta5: float = 1.0                  # logit-skala för bäst av 5
    mov: float = 0.0                    # segermarginal: K x (vinnarens games-andel / 0.58)^mov
    inact: float = 0.0                  # efter uppehåll: K x (1 + inact x min(dagar/180, 1)) i första matchen
    ovr: dict = field(default_factory=dict)
    last: dict = field(default_factory=dict)
    srf: dict = field(default_factory=dict)
    n_ovr: dict = field(default_factory=dict)
    n_srf: dict = field(default_factory=dict)

    def predict(self, w: str, l: str, surface: str, best_of: int) -> float:
        d = (self.alpha * (self.srf.get((w, surface), 1500.0) - self.srf.get((l, surface), 1500.0))
             + (1 - self.alpha) * (self.ovr.get(w, 1500.0) - self.ovr.get(l, 1500.0)))
        p = 1.0 / (1.0 + 10 ** (-d / 400.0))
        return _sig(self.beta5 * _logit(p)) if best_of == 5 else p

    def _k(self, n: int, tour_level: bool) -> float:
        return self.k_a / (n + self.k_b) ** self.k_c * (1.0 if tour_level else self.k_lower)

    def update(self, w: str, l: str, surface: Optional[str], tour_level: bool, row=None) -> None:
        mult = 1.0
        if self.mov and row is not None and row.get("games"):
            wg, lg = row["games"]
            mult *= (wg / (wg + lg) / 0.58) ** self.mov
        day = row.get("day") if row is not None else None
        gap_mult = {}
        for pl in (w, l):
            g = 1.0
            if self.inact and day is not None and pl in self.last:
                g += self.inact * min((day - self.last[pl]) / 180.0, 1.0) if day - self.last[pl] > 45 else 0.0
            gap_mult[pl] = g
            if day is not None:
                self.last[pl] = day
        for book, cnt, key_w, key_l in ((self.ovr, self.n_ovr, w, l),) + (
                ((self.srf, self.n_srf, (w, surface), (l, surface)),) if surface else ()):
            rw, rl = book.get(key_w, 1500.0), book.get(key_l, 1500.0)
            e = 1.0 / (1.0 + 10 ** ((rl - rw) / 400.0))
            nw, nl = cnt.get(key_w, 0), cnt.get(key_l, 0)
            book[key_w] = rw + self._k(nw, tour_level) * (1 - e) * mult * gap_mult[w]
            book[key_l] = rl - self._k(nl, tour_level) * (1 - e) * mult * gap_mult[l]
            cnt[key_w], cnt[key_l] = nw + 1, nl + 1


@dataclass
class PointModel:
    eta: float = 0.004                  # steg per servepoäng (totalbetyg)
    eta_srf: float = 0.004              # steg för underlagsbetyg
    lam: float = 1.0                    # vikt för underlagsbetyg i prognosen
    lower_w: float = 1.0                # vikt för lägre nivåers poäng
    s: dict = field(default_factory=dict)
    r: dict = field(default_factory=dict)
    ss: dict = field(default_factory=dict)
    rs: dict = field(default_factory=dict)
    mu: float = 0.55                    # logit av ligans servepoängsandel (~0.635), lärs löpande

    def q(self, srv: str, ret: str, surface: str) -> float:
        return _sig(self.mu + self.s.get(srv, 0.0) - self.r.get(ret, 0.0)
                    + self.lam * (self.ss.get((srv, surface), 0.0) - self.rs.get((ret, surface), 0.0)))

    def predict(self, w: str, l: str, surface: str, best_of: int) -> float:
        qw, ql = self.q(w, l, surface), self.q(l, w, surface)
        return markov_match_win_probability(min(max(qw, 0.05), 0.95), min(max(ql, 0.05), 0.95), best_of)

    def update(self, w: str, l: str, surface: Optional[str], tour_level: bool, row=None) -> None:
        if row is None:
            return
        wt = 1.0 if tour_level else self.lower_w
        for srv, ret, pref in ((w, l, "w"), (l, w, "l")):
            n = row[f"{pref}_svpt"]
            won = row[f"{pref}_1stWon"] + row[f"{pref}_2ndWon"]
            if not (n == n and won == won) or n < 10 or won > n:     # NaN eller orimligt -> ingen uppdatering
                continue
            q = self.q(srv, ret, surface or "")
            g = (won - n * q) * wt
            self.s[srv] = self.s.get(srv, 0.0) + self.eta * g
            self.r[ret] = self.r.get(ret, 0.0) - self.eta * g
            if surface:
                self.ss[(srv, surface)] = self.ss.get((srv, surface), 0.0) + self.eta_srf * g
                self.rs[(ret, surface)] = self.rs.get((ret, surface), 0.0) - self.eta_srf * g
            self.mu += 1e-5 * g


def run_models(tour: str, models: dict, history: Optional[pd.DataFrame] = None,
               rows: Optional[list[dict]] = None) -> list[dict]:
    """Kör modellerna kronologiskt; returnerar testraderna (steg 1) med p_<modellnamn> = P(vinnaren)."""
    history = history if history is not None else load_history(tour)
    rows = rows if rows is not None else eval_rows(tour)
    want: dict[tuple, list[dict]] = {}
    for r in rows:
        want.setdefault((r["w_pid"], r["l_pid"]), []).append(r)
    out = []
    from src.data_fetchers.tennis_biometrics_loader import parse_sackmann_score
    cols = ["winner_pid", "loser_pid", "surface", "tourney_date", "best_of", "is_tour",
            "w_svpt", "w_1stWon", "w_2ndWon", "l_svpt", "l_1stWon", "l_2ndWon", "score"]
    day0 = history["tourney_date"].min()
    for t in history[cols].itertuples(index=False):
        w, l = t.winner_pid, t.loser_pid
        surface = SURFACES.get(t.surface) if isinstance(t.surface, str) else None
        if t.is_tour and (w, l) in want and surface:
            d = t.tourney_date
            lo, hi = (d - pd.Timedelta(days=3)).date().isoformat(), (d + pd.Timedelta(days=21)).date().isoformat()
            hits = [r for r in want[(w, l)] if lo <= r["date"] <= hi and "_used" not in r]
            if len(hits) == 1:
                r = dict(hits[0])
                hits[0]["_used"] = True
                bo = int(t.best_of) if t.best_of in (3, 5) else 3
                for name, m in models.items():
                    r[f"p_{name}"] = m.predict(w, l, surface, bo)
                out.append(r)
        sc = parse_sackmann_score(t.score)
        rowd = {"w_svpt": t.w_svpt, "w_1stWon": t.w_1stWon, "w_2ndWon": t.w_2ndWon,
                "l_svpt": t.l_svpt, "l_1stWon": t.l_1stWon, "l_2ndWon": t.l_2ndWon,
                "games": (sc[0], sc[1]) if sc else None, "day": (t.tourney_date - day0).days}
        for m in models.values():
            m.update(w, l, surface, bool(t.is_tour), rowd)
    for r in rows:
        r.pop("_used", None)
    return out


def fit_stack(rows: list[dict], keys: list[str]) -> list[float]:
    """Symmetrisk logistisk kombination utan intercept: P(vinnare) = sigmoid(sum b_k * logit(p_k)).
    Maximum likelihood (konvex) - vikterna skattas ur data, inga handpåläggningar."""
    import numpy as np
    from scipy.optimize import minimize
    X = np.array([[_logit(r[k]) for k in keys] for r in rows])

    def nll(b):
        z = X @ b
        return float(np.sum(np.logaddexp(0, -z)))

    def grad(b):
        z = X @ b
        return -(X.T @ (1 / (1 + np.exp(z))))
    res = minimize(nll, np.full(len(keys), 1.0 / len(keys)), jac=grad, method="BFGS")
    return list(res.x)


def apply_stack(rows: list[dict], keys: list[str], b: list[float], name: str = "p_stack") -> None:
    for r in rows:
        r[name] = _sig(sum(bk * _logit(r[k]) for bk, k in zip(b, keys)))
