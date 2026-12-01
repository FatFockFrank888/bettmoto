"""Fotbollsmodellen (FOTBOLLSSTUDIEN 2026-12-01): 1X2, Över/Under och asiatiskt handikapp ur en exakt
resultatfördelning. GRATIS, deterministisk. Samma motor som NHL (src/models/nhl_model.poisson_ridge).

  modell A (mål):         log E[mål_T] = c + h*hemma + ny_a*nyT - ny_f*nyO + anfall_T - försvar_O
  modell B (skott x avslut): log E[skott på mål_T] = cs + hs*hemma + ny.. + skottanfall_T - skottförsvar_O
                           log E[mål | skott] = log(skott) + cc + hc*hemma + avslut_T - skottkvalitet_O
  blandning: lambda = lambda_A^(1-w) * lambda_B^w   (w väljs i backtestet)
  ny = laget spelar sin första säsong i ligan (fanns inte där förra säsongen) - uppflyttade lag får en
  UPPMÄTT nivå i stället för ligasnittet (annars överskattas de systematiskt hela hösten).
  Dixon-Coles: oberoende Poisson underskattar 0-0/1-1 (fler oavgjorda) - tau-korrektion med rho skattad
  ur ligans träningsmatcher (maximum likelihood på ett rutnät).
Allt per liga, tidsviktat, ridge-prior = krympning mot ligasnittet.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Literal, Optional, Sequence

import numpy as np
from scipy.special import gammaln

from src.models.nhl_model import poisson_ridge

MAX_GOALS = 10


@dataclass(frozen=True)
class FootballParams:
    half_life_days: float = 240.0
    window_days: int = 730
    blend_b: float = 0.5                # vikt för skottmodellen B (0 = bara mål, 1 = bara skott)
    prior_sd: dict = field(default_factory=lambda: {"att": 0.20, "def": 0.20, "satt": 0.15, "sdef": 0.15,
                                                    "fin": 0.10, "sq": 0.10, "new": 1.0})
    dc: Literal["league", "fixed", "off"] = "league"
    dc_rho: float = -0.08               # vid dc="fixed"
    use_new_team: bool = True


@dataclass
class FittedFootball:
    params: FootballParams
    as_of: date
    n_games: int
    coef_a: dict
    coef_b: Optional[dict]
    rho: float
    new_teams: set

    def lambdas(self, home: str, away: str) -> tuple[float, float]:
        nh, na = home in self.new_teams, away in self.new_teams

        def lam_a(t, o, is_home, new_t, new_o):
            c = self.coef_a
            return c["c"] + (c["h"] if is_home else 0.0) + c["na"] * new_t - c["nd"] * new_o \
                + c["att"].get(t, 0.0) - c["def"].get(o, 0.0)

        def lam_b(t, o, is_home, new_t, new_o):
            c = self.coef_b
            s = c["cs"] + (c["hs"] if is_home else 0.0) + c["na"] * new_t - c["nd"] * new_o \
                + c["satt"].get(t, 0.0) - c["sdef"].get(o, 0.0)
            v = c["cc"] + (c["hc"] if is_home else 0.0) + c["fin"].get(t, 0.0) - c["sq"].get(o, 0.0)
            return s + v

        w = self.params.blend_b if self.coef_b is not None else 0.0
        out = []
        for t, o, is_home, nt, no in ((home, away, True, nh, na), (away, home, False, na, nh)):
            eta = (1 - w) * lam_a(t, o, is_home, nt, no) + (w * lam_b(t, o, is_home, nt, no) if w else 0.0)
            out.append(float(np.exp(eta)))
        return out[0], out[1]

    def distribution(self, home: str, away: str) -> "ScoreDist":
        lh, la = self.lambdas(home, away)
        return ScoreDist(score_matrix(lh, la, self.rho), lh, la)


def _new_flags(recs: Sequence[dict], all_recs: Sequence[dict]) -> dict[tuple[str, str], bool]:
    """{(säsong, lag): första säsongen i ligan} - laget fanns inte i ligan säsongen innan (bara när den
    föregående säsongen finns i datan; annars okänt = inte ny)."""
    by_season: dict[str, set[str]] = {}
    for r in all_recs:
        by_season.setdefault(r["season"], set()).update((r["home"], r["away"]))
    seasons = sorted(by_season)
    out = {}
    for i, s in enumerate(seasons):
        if i == 0:
            continue
        prev = by_season[seasons[i - 1]]
        for t in by_season[s]:
            out[(s, t)] = t not in prev
    return out


def fit(records: Sequence[dict], as_of: date, params: FootballParams = FootballParams(),
        current_season: Optional[str] = None) -> Optional[FittedFootball]:
    """records = EN ligas matcher (alla säsonger). Tränar på matcher FÖRE as_of inom fönstret."""
    lo = (as_of - timedelta(days=params.window_days)).isoformat()
    train = [r for r in records if lo <= r["date"] < as_of.isoformat()]
    if len(train) < 150:
        return None
    new = _new_flags(train, records) if params.use_new_team else {}
    teams = sorted({r["home"] for r in train} | {r["away"] for r in train})
    ti = {t: i for i, t in enumerate(teams)}
    nt = len(teams)
    age = np.array([(as_of - date.fromisoformat(r["date"])).days for r in train], dtype=float)
    wg = 0.5 ** (age / params.half_life_days)
    sd = params.prior_sd

    def prec(groups):
        out = [0.0, 0.0, 1.0 / sd["new"] ** 2, 1.0 / sd["new"] ** 2]
        for g, n in groups:
            out += [1.0 / sd[g] ** 2] * n
        return np.array(out)

    def design(target_key_home, target_key_away, use_offset=False):
        rows, ys, ws = [], [], []
        for k, r in enumerate(train):
            for s, (t, o) in enumerate(((r["home"], r["away"]), (r["away"], r["home"]))):
                y = r[target_key_home] if s == 0 else r[target_key_away]
                if y is None:
                    continue
                rows.append((t, o, s == 0, new.get((r["season"], t), False), new.get((r["season"], o), False)))
                ys.append(y)
                ws.append(wg[k])
        X = np.zeros((len(rows), 4 + 2 * nt))
        for j, (t, o, home, nwt, nwo) in enumerate(rows):
            X[j, 0] = 1.0
            X[j, 1] = 1.0 if home else 0.0
            X[j, 2] = 1.0 if nwt else 0.0
            X[j, 3] = -1.0 if nwo else 0.0
            X[j, 4 + ti[t]] = 1.0
            X[j, 4 + nt + ti[o]] = -1.0
        return X, np.array(ys, dtype=float), np.array(ws)

    Xa, ya, wa = design("hg", "ag")
    ba = poisson_ridge(Xa, ya, np.zeros(len(ya)), wa, prec([("att", nt), ("def", nt)]))
    coef_a = {"c": ba[0], "h": ba[1], "na": ba[2], "nd": ba[3],
              "att": {t: ba[4 + i] for t, i in ti.items()}, "def": {t: ba[4 + nt + i] for t, i in ti.items()}}
    coef_b = None
    if params.blend_b > 0:
        Xs, ys, ws = design("hst", "ast")
        bs = poisson_ridge(Xs, ys, np.zeros(len(ys)), ws, prec([("satt", nt), ("sdef", nt)]))
        # avslut: mål givet skott på mål, per lag och match (skott 0 -> ingen observation; självmål ignoreras)
        crow, cy, co, cw = [], [], [], []
        for k, r in enumerate(train):
            for s, (t, o) in enumerate(((r["home"], r["away"]), (r["away"], r["home"]))):
                sot = r["hst"] if s == 0 else r["ast"]
                g = r["hg"] if s == 0 else r["ag"]
                if not sot:
                    continue
                crow.append((t, o, s == 0))
                cy.append(min(g, sot))
                co.append(math.log(sot))
                cw.append(wg[k])
        Xc = np.zeros((len(crow), 2 + 2 * nt))
        for j, (t, o, home) in enumerate(crow):
            Xc[j, 0] = 1.0
            Xc[j, 1] = 1.0 if home else 0.0
            Xc[j, 2 + ti[t]] = 1.0
            Xc[j, 2 + nt + ti[o]] = -1.0
        pc = np.array([0.0, 0.0] + [1.0 / sd["fin"] ** 2] * nt + [1.0 / sd["sq"] ** 2] * nt)
        bc = poisson_ridge(Xc, np.array(cy, dtype=float), np.array(co), np.array(cw), pc)
        coef_b = {"cs": bs[0], "hs": bs[1], "na": bs[2], "nd": bs[3],
                  "satt": {t: bs[4 + i] for t, i in ti.items()}, "sdef": {t: bs[4 + nt + i] for t, i in ti.items()},
                  "cc": bc[0], "hc": bc[1], "fin": {t: bc[2 + i] for t, i in ti.items()},
                  "sq": {t: bc[2 + nt + i] for t, i in ti.items()}}
    season_now = current_season or max(r["season"] for r in train)
    new_now = {t for (s, t), v in _new_flags(train, records).items() if s == season_now and v} if params.use_new_team else set()
    fitted = FittedFootball(params=params, as_of=as_of, n_games=len(train), coef_a=coef_a, coef_b=coef_b,
                            rho=0.0, new_teams=new_now)
    if params.dc == "fixed":
        fitted.rho = params.dc_rho
    elif params.dc == "league":
        fitted.rho = _fit_rho(train, fitted, wg, new)
    return fitted


def _fit_rho(train: Sequence[dict], fitted: FittedFootball, wg: np.ndarray, new: dict) -> float:
    """Dixon-Coles rho: maximerar den viktade log-likelihooden för tau-korrektionen (rutnät -0.25..0.15).
    Vektoriserat: bara matcher med 0-0, 0-1, 1-0 eller 1-1 påverkas av tau."""
    lh = np.empty(len(train))
    la = np.empty(len(train))
    saved = fitted.new_teams
    for i, r in enumerate(train):
        fitted.new_teams = {t for t in (r["home"], r["away"]) if new.get((r["season"], t), False)}
        lh[i], la[i] = fitted.lambdas(r["home"], r["away"])
    fitted.new_teams = saved
    hg = np.array([r["hg"] for r in train])
    ag = np.array([r["ag"] for r in train])
    m00, m01, m10, m11 = (hg == 0) & (ag == 0), (hg == 0) & (ag == 1), (hg == 1) & (ag == 0), (hg == 1) & (ag == 1)
    best, best_ll = 0.0, -np.inf
    for rho in np.arange(-0.25, 0.151, 0.01):
        t = np.ones(len(train))
        t[m00] = 1 - lh[m00] * la[m00] * rho
        t[m01] = 1 + lh[m01] * rho
        t[m10] = 1 + la[m10] * rho
        t[m11] = 1 - rho
        if np.any(t <= 0):
            continue
        ll = float(np.sum(wg * np.log(t)))
        if ll > best_ll:
            best, best_ll = float(rho), ll
    return best


def _tau(x: int, y: int, lh: float, la: float, rho: float) -> float:
    if x == 0 and y == 0:
        return 1 - lh * la * rho
    if x == 0 and y == 1:
        return 1 + lh * rho
    if x == 1 and y == 0:
        return 1 + la * rho
    if x == 1 and y == 1:
        return 1 - rho
    return 1.0


def _pois(lam: float, n: int) -> np.ndarray:
    k = np.arange(n + 1)
    return np.exp(-lam + k * np.log(max(lam, 1e-9)) - gammaln(k + 1))


def score_matrix(lh: float, la: float, rho: float = 0.0) -> np.ndarray:
    m = np.outer(_pois(lh, MAX_GOALS), _pois(la, MAX_GOALS))
    if rho:
        for x in (0, 1):
            for y in (0, 1):
                m[x, y] *= max(_tau(x, y, lh, la, rho), 0.0)
    return m / m.sum()


@dataclass
class ScoreDist:
    m: np.ndarray
    lh: float
    la: float

    def x12(self) -> tuple[float, float, float]:
        h, a = np.indices(self.m.shape)
        return float(self.m[h > a].sum()), float(self.m[h == a].sum()), float(self.m[h < a].sum())

    def over(self, line: float) -> float:
        h, a = np.indices(self.m.shape)
        return float(self.m[(h + a) > line].sum())

    def ah_home(self, line: float) -> tuple[float, float, float]:
        """Asiatiskt handikapp för HEMMALAGET med linjen `line` (t.ex. -0.75): (P(vinst), P(push), P(förlust))
        per HALV-insats för kvartslinjer (delas i line-0.25 och line+0.25) - returneras som förväntade
        andelar av insatsen: vinst = andel av insatsen som vinner, push = andel som återbetalas."""
        parts = [line - 0.25, line + 0.25] if abs((line * 4) % 2 - 1) < 1e-9 else [line]
        h, a = np.indices(self.m.shape)
        margin = h - a
        win = push = loss = 0.0
        for ln in parts:
            v = margin + ln
            win += float(self.m[v > 1e-9].sum()) / len(parts)
            push += float(self.m[np.abs(v) <= 1e-9].sum()) / len(parts)
            loss += float(self.m[v < -1e-9].sum()) / len(parts)
        return win, push, loss


def ah_settle(hg: int, ag: int, line: float) -> float:
    """Andel av insatsen som VINNER (1), återbetalas (0.5 vid halv/kvarts push) räknat som nettoutfall:
    returnerar (andel vunnen, andel push, andel förlorad) sammanslaget till ett tal i [-1, 1] per enhet:
    +1 hel vinst, +0.5 halv vinst, 0 push, -0.5 halv förlust, -1 förlust (utan odds)."""
    parts = [line - 0.25, line + 0.25] if abs((line * 4) % 2 - 1) < 1e-9 else [line]
    s = 0.0
    for ln in parts:
        v = hg - ag + ln
        s += (1.0 if v > 1e-9 else -1.0 if v < -1e-9 else 0.0) / len(parts)
    return s
