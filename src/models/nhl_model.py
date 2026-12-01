"""NHL-modellen (2026-12-01): sida (moneyline inkl. förlängning/straffar), puckline och totaler.

GRATIS, deterministisk Python. Allt skattas ur NHL:s egna matchdata (src/data_fetchers/nhl_api.py) -
inga handpåläggningar, inga gissade konstanter som inte har skattats ur data.

1) VANLIGT SPEL (0:00-55:00). Målen per lag ~ oberoende Poisson. Förväntningen ur en Poisson-
   regression med ridge-prior (= empirisk Bayes: varje effekt krymps mot ligasnittet, hårt när
   underlaget är tunt), tidsviktad med halveringstid:
     modell "A" (mål):  log E[mål_T] = c + h*hemma + anfall_T - försvar_O - målvakt_G
     modell "B" (skott x avslut):
        log E[skott_T] = c_s + h_s*hemma + skottanfall_T - skottförsvar_O
        log E[mål | skott] = log(skott) + c_c + h_c*hemma + avslut_T - skottkvalitet_O - målvakt_G
   G = motståndarens startmålvakt. Vilken variant och vilka priorer som används avgörs av
   walk-forward-backtestet (src/backtest/nhl_walkforward.py), inte här.
2) SLUTMINUTERNA (55:00-60:00): tom bur, 6 mot 5 och sena mål följer ställningen, inte lagens
   vanliga takt. Fördelningen av sena mål (ledande, jagande) givet målskillnaden vid 55:00
   (0, 1, 2, 3+) räknas EMPIRISKT ur sparade matcher (late_table) - så blir puckline +-1.5
   (som i NHL avgörs av tomma mål) och totaler rätt utan en gissad tom-bur-modell.
3) FÖRLÄNGNING/STRAFFAR: oavgjort efter ordinarie tid -> vinnaren får +1 mål (NHL:s, ESPN:s och
   Kambis gemensamma konvention, verifierad live). P(avgörs i förlängningen) och hemmalagets andel
   av straffläggningarna skattas ur datan; i förlängningen vinner hemmalaget med andelen
   lambda_h / (lambda_h + lambda_b) (först att göra mål, samma takt som i vanligt spel).
Resultatet är en EXAKT fördelning över slutresultatet (inkl. förlängning) - alla marknader läses ur
samma fördelning, så de motsäger aldrig varandra.

Okänd startmålvakt: fördelningen blir en blandning över lagets målvakter (vikt = andel av lagets
senaste starter). main.py behandlar en okänd målvakt som en osäker nyckelspelare (bara skuggspel).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Optional, Sequence

import numpy as np
from scipy.special import gammaln

MAX_BASE = 13          # mål per lag före 55:00 som räknas explicit (P(>13) ~ 1e-6 vid lambda 3)
MAX_LATE = 4           # sena mål per lag (55-60) - fler läggs i 4
LATE_ALPHA = 0.1       # pseudoräkning per cell i den empiriska sentabellen (inga nollor i svansen)

Model = Literal["A", "B"]


@dataclass(frozen=True)
class NhlParams:
    model: Model = "B"
    half_life_days: float = 120.0
    window_days: int = 450
    # Ligaövergripande nivåer som ändras snabbare än lagens styrka (backtestet visade: sena mål per
    # match 0.75 -> 0.84 på tre säsonger - lagen tar ut målvakten allt tidigare; andelen oavgjorda vid
    # 55:00 varierar mellan säsonger). None = av. Väljs i walk-forward-backtestet.
    late_half_life_days: Optional[float] = None     # tidsvikt för sentabell + förlängningsandelar
    level_half_life_days: Optional[float] = None    # ligans målnivå (multiplikator på lambda)
    tie_half_life_days: Optional[float] = None      # andel oavgjort/enmålsledning vid 55:00 (marginalfaktorer)
    prior_sd: dict = field(default_factory=lambda: {
        "att": 0.10, "def": 0.10, "gk": 0.08,                       # modell A
        "satt": 0.08, "sdef": 0.08, "fin": 0.08, "sq": 0.06,        # modell B (gk delas)
    })


# Parametrarna som används i drift - VALDA på valideringssäsongen 2024-25 (scripts/nhl_backtest.py
# --tune, 54 varianter: modell A/B x halveringstid 60/120/240 d x priorskala 0.5/1/2 x målvaktsprior
# 0.5/1/2). Bäst: modell B (skott x avslut), halveringstid 240 d, standardpriorer - snitt -0.0085 i
# log-loss mot baslinjen över fem marknader, moneyline -0.020. A (bara mål) var sämre i alla varianter.
# Steg 2 (--tune2, samma valideringssäsong): ligans målnivå med halveringstid 60 d förbättrade (-0.00863);
# tidsviktad sentabell och marginalfaktorer för oavgjort/enmålsledning gav INGEN förbättring där och
# används därför inte (de hade bara hjälpt på testsäsongerna - att välja dem vore att anpassa efter
# testdatan). Testperioden (2025-26 + 2026-27, aldrig sedd vid valet) - se CLAUDE.md avsnitt 22.
LIVE_PARAMS = NhlParams(model="B", half_life_days=240.0, level_half_life_days=60.0)


# ------------------------------------------------------------------ Poisson-regression med ridge
def poisson_ridge(X: np.ndarray, y: np.ndarray, offset: np.ndarray, w: np.ndarray, prec: np.ndarray,
                  max_iter: int = 60, tol: float = 1e-9) -> np.ndarray:
    """max  sum w*(y*eta - exp(eta)) - 0.5*sum prec*beta^2,  eta = X beta + offset  (Newton + linjesök).
    prec = 0 för openaliserade parametrar (intercept, hemmafördel)."""
    beta = np.zeros(X.shape[1])
    exposure = np.exp(offset)
    beta[0] = np.log(max(np.sum(w * y), 1e-9) / max(np.sum(w * exposure), 1e-9))   # kolumn 0 = intercept

    def objective(b: np.ndarray) -> float:
        eta = X @ b + offset
        return float(np.sum(w * (y * eta - np.exp(eta))) - 0.5 * np.sum(prec * b * b))

    f = objective(beta)
    for _ in range(max_iter):
        eta = X @ beta + offset
        mu = np.exp(eta)
        grad = X.T @ (w * (y - mu)) - prec * beta
        hess = (X * (w * mu)[:, None]).T @ X + np.diag(prec)
        step = np.linalg.solve(hess, grad)
        t = 1.0
        while True:
            cand = beta + t * step
            fc = objective(cand)
            if fc >= f - 1e-12 or t < 1e-8:
                break
            t *= 0.5
        beta, f = cand, fc
        if np.max(np.abs(t * step)) < tol:
            break
    return beta


# ------------------------------------------------------------------ empiriska delar
def _age_weights(records: Sequence[dict], as_of: Optional[datetime], half_life: Optional[float]) -> list[float]:
    if as_of is None or not half_life:
        return [1.0] * len(records)
    return [0.5 ** ((as_of - datetime.fromisoformat(r["start_utc"])).total_seconds() / 86400.0 / half_life)
            for r in records]


def late_table(records: Sequence[dict], as_of: Optional[datetime] = None,
               half_life: Optional[float] = None) -> dict[int, np.ndarray]:
    """{k: P[sena mål ledande, sena mål jagande]} för |målskillnad vid 55:00| = k (0, 1, 2, 3 = 3+).
    k = 0: symmetrisk (rad = hemma, kolumn = borta, speglad och medelvärdesbildad). Valfritt
    tidsviktad (halveringstid i dagar räknat från as_of) - tom-bur-beteendet förändras över tid."""
    n = MAX_LATE + 1
    counts = {k: np.full((n, n), LATE_ALPHA) for k in range(4)}
    for r, w in zip(records, _age_weights(records, as_of, half_life)):
        d0 = r["base"][0] - r["base"][1]
        lh, la = min(r["late"][0], MAX_LATE), min(r["late"][1], MAX_LATE)
        k = min(abs(d0), 3)
        if d0 > 0:
            counts[k][lh, la] += w
        elif d0 < 0:
            counts[k][la, lh] += w
        else:
            counts[0][lh, la] += 0.5 * w
            counts[0][la, lh] += 0.5 * w
    return {k: m / m.sum() for k, m in counts.items()}


def overtime_rates(records: Sequence[dict], as_of: Optional[datetime] = None,
                   half_life: Optional[float] = None) -> tuple[float, float, int]:
    """(P(avgörs i förlängningen | oavgjort), hemmalagets andel av straffläggningarna, antal)."""
    ot = [r for r in records if r["last_period"] in ("OT", "SO")]
    if not ot:
        return 0.6, 0.5, 0
    w = _age_weights(ot, as_of, half_life)
    w_so = sum(wi for r, wi in zip(ot, w) if r["last_period"] == "SO")
    w_so_home = sum(wi for r, wi in zip(ot, w) if r["last_period"] == "SO" and r["ot_winner"] == "home")
    p_ot = (sum(w) - w_so + 1.0) / (sum(w) + 2.0)
    p_so_home = (w_so_home + 1.0) / (w_so + 2.0)
    return p_ot, p_so_home, len(ot)


# ------------------------------------------------------------------ anpassning
@dataclass
class FittedNhl:
    params: NhlParams
    as_of: datetime
    n_games: int
    coef: dict                       # gruppnamn -> {nyckel: värde}; "c"/"h" (A), "cs"/"hs"/"cc"/"hc" (B)
    late: dict[int, np.ndarray]
    p_ot: float
    p_so_home: float
    goalie_starts: dict              # lag -> [(målvakt, starter senaste 20)]
    level: float = 1.0               # ligans aktuella målnivå (multiplikator på lambda, 1 = av)
    tie_factor: float = 1.0          # P(oavgjort vid 55:00): faktiskt / oberoende Poisson (1 = av)
    one_factor: float = 1.0          # P(enmålsledning vid 55:00): faktiskt / oberoende Poisson (1 = av)

    def expected_goals(self, home: str, away: str, home_goalie: Optional[int], away_goalie: Optional[int]
                       ) -> tuple[float, float]:
        """Förväntade mål före 55:00 (hemma, borta). home_goalie = HEMMALAGETS målvakt (påverkar bortamålen)."""
        return (self._lam(home, away, away_goalie, is_home=True),
                self._lam(away, home, home_goalie, is_home=False))

    def _lam(self, team: str, opp: str, opp_goalie: Optional[int], is_home: bool) -> float:
        return self.level * _raw_lam(self.params.model, self.coef, team, opp, opp_goalie, is_home)

    def goalie_mix(self, team: str) -> list[tuple[int, float]]:
        """Okänd startmålvakt: lagets målvakter viktade efter andel av de senaste starterna."""
        starts = self.goalie_starts.get(team) or []
        tot = sum(n for _, n in starts)
        return [(g, n / tot) for g, n in starts] if tot else []

    def distribution(self, home: str, away: str, home_goalies: Sequence[tuple[Optional[int], float]],
                     away_goalies: Sequence[tuple[Optional[int], float]]) -> "GameDistribution":
        """Slutresultatets fördelning, blandad över målvaktsscenarier [(målvakt, vikt)]."""
        total = None
        exp_base = [0.0, 0.0]
        for hg, hw in home_goalies or [(None, 1.0)]:
            for ag, aw in away_goalies or [(None, 1.0)]:
                wgt = hw * aw
                if wgt <= 0:
                    continue
                lh, la = self.expected_goals(home, away, hg, ag)
                exp_base[0] += wgt * lh
                exp_base[1] += wgt * la
                m = final_score_pmf(lh, la, self.late, self.p_ot, self.p_so_home, self.tie_factor, self.one_factor)
                total = m * wgt if total is None else total + m * wgt
        assert total is not None
        return GameDistribution(total / total.sum(), exp_base[0], exp_base[1])


def _raw_lam(model: str, c: dict, team: str, opp: str, opp_goalie: Optional[int], is_home: bool) -> float:
    g = c["gk"].get(opp_goalie, 0.0) if opp_goalie is not None else 0.0
    if model == "A":
        return float(np.exp(c["c"] + (c["h"] if is_home else 0.0) + c["att"].get(team, 0.0) - c["def"].get(opp, 0.0) - g))
    shots = c["cs"] + (c["hs"] if is_home else 0.0) + c["satt"].get(team, 0.0) - c["sdef"].get(opp, 0.0)
    conv = c["cc"] + (c["hc"] if is_home else 0.0) + c["fin"].get(team, 0.0) - c["sq"].get(opp, 0.0) - g
    return float(np.exp(shots + conv))


def _p_margin01(lh: float, la: float) -> tuple[float, float]:
    """(P(oavgjort), P(|målskillnad| = 1)) under oberoende Poisson."""
    m = np.outer(_poisson_pmf(lh, MAX_BASE), _poisson_pmf(la, MAX_BASE))
    return float(np.trace(m)), float(np.trace(m, 1) + np.trace(m, -1))


def _team_index(records: Sequence[dict]) -> list[str]:
    return sorted({r["home"] for r in records} | {r["away"] for r in records})


def fit(records: Sequence[dict], as_of: datetime, params: NhlParams = NhlParams(),
        empirical_records: Optional[Sequence[dict]] = None) -> Optional[FittedNhl]:
    """Anpassar modellen på matcher som STARTADE före as_of (inom fönstret). empirical_records
    (default: samma) används för sentabellen och förlängningsandelarna - de är ligaövergripande och
    kan räknas på fler säsonger. None om underlaget är för tunt (< 100 matcher)."""
    lo = (as_of - timedelta(days=params.window_days)).isoformat()
    hi = as_of.isoformat()
    train = [r for r in records if lo <= r["start_utc"] < hi]
    if len(train) < 100:
        return None
    emp = [r for r in (empirical_records if empirical_records is not None else records) if r["start_utc"] < hi]
    teams = _team_index(train)
    goalies = sorted({s["goalie"] for r in train for s in r["stints"]} | {g for r in train for g in r["starters"].values()})
    ti = {t: i for i, t in enumerate(teams)}
    gi = {g: i for i, g in enumerate(goalies)}
    nt, ng = len(teams), len(goalies)
    age = np.array([(as_of - datetime.fromisoformat(r["start_utc"])).total_seconds() / 86400.0 for r in train])
    wgame = 0.5 ** (age / params.half_life_days)
    sd = params.prior_sd
    coef: dict = {}

    def prec_vec(groups: list[tuple[str, int]]) -> np.ndarray:
        out = [0.0, 0.0]
        for name, n in groups:
            out += [1.0 / sd[name] ** 2] * n
        return np.array(out)

    if params.model == "A":
        # [c, h, att(nt), def(nt), gk(ng)]
        n_obs = 2 * len(train)
        X = np.zeros((n_obs, 2 + 2 * nt + ng))
        y = np.zeros(n_obs)
        w = np.repeat(wgame, 2)
        for k, r in enumerate(train):
            for s, (team, opp, opp_goalie) in enumerate(((r["home"], r["away"], r["starters"]["away"]),
                                                         (r["away"], r["home"], r["starters"]["home"]))):
                row = 2 * k + s
                X[row, 0] = 1.0
                X[row, 1] = 1.0 if s == 0 else 0.0
                X[row, 2 + ti[team]] = 1.0
                X[row, 2 + nt + ti[opp]] = -1.0
                X[row, 2 + 2 * nt + gi[opp_goalie]] = -1.0
                y[row] = r["base"][s]
        beta = poisson_ridge(X, y, np.zeros(n_obs), w, prec_vec([("att", nt), ("def", nt), ("gk", ng)]))
        coef = {"c": beta[0], "h": beta[1],
                "att": {t: beta[2 + i] for t, i in ti.items()},
                "def": {t: beta[2 + nt + i] for t, i in ti.items()},
                "gk": {g: beta[2 + 2 * nt + i] for g, i in gi.items()}}
    else:
        # skott: [cs, hs, satt(nt), sdef(nt)]
        n_obs = 2 * len(train)
        Xs = np.zeros((n_obs, 2 + 2 * nt))
        ys = np.zeros(n_obs)
        ws = np.repeat(wgame, 2)
        for k, r in enumerate(train):
            for s, (team, opp) in enumerate(((r["home"], r["away"]), (r["away"], r["home"]))):
                row = 2 * k + s
                Xs[row, 0] = 1.0
                Xs[row, 1] = 1.0 if s == 0 else 0.0
                Xs[row, 2 + ti[team]] = 1.0
                Xs[row, 2 + nt + ti[opp]] = -1.0
                ys[row] = r["shots_base"][s]
        bs = poisson_ridge(Xs, ys, np.zeros(n_obs), ws, prec_vec([("satt", nt), ("sdef", nt)]))
        # avslut per målvaktsperiod: [cc, hc, fin(nt), sq(nt), gk(ng)], offset log(skott)
        rows_c = []
        for k, r in enumerate(train):
            for st in r["stints"]:
                if st["shots"] <= 0:
                    continue
                defending = st["side"]
                shooter_home = defending == "away"
                team = r["home"] if shooter_home else r["away"]
                opp = r["away"] if shooter_home else r["home"]
                rows_c.append((k, team, opp, st["goalie"], shooter_home, st["shots"], st["goals"]))
        Xc = np.zeros((len(rows_c), 2 + 2 * nt + ng))
        yc = np.zeros(len(rows_c))
        oc = np.zeros(len(rows_c))
        wc = np.zeros(len(rows_c))
        for j, (k, team, opp, goalie, sh_home, shots, goals) in enumerate(rows_c):
            Xc[j, 0] = 1.0
            Xc[j, 1] = 1.0 if sh_home else 0.0
            Xc[j, 2 + ti[team]] = 1.0
            Xc[j, 2 + nt + ti[opp]] = -1.0
            Xc[j, 2 + 2 * nt + gi[goalie]] = -1.0
            yc[j], oc[j], wc[j] = goals, np.log(shots), wgame[k]
        bc = poisson_ridge(Xc, yc, oc, wc, prec_vec([("fin", nt), ("sq", nt), ("gk", ng)]))
        coef = {"cs": bs[0], "hs": bs[1],
                "satt": {t: bs[2 + i] for t, i in ti.items()}, "sdef": {t: bs[2 + nt + i] for t, i in ti.items()},
                "cc": bc[0], "hc": bc[1],
                "fin": {t: bc[2 + i] for t, i in ti.items()}, "sq": {t: bc[2 + nt + i] for t, i in ti.items()},
                "gk": {g: bc[2 + 2 * nt + i] for g, i in gi.items()}}
    p_ot, p_so_home, _ = overtime_rates(emp, as_of, params.late_half_life_days)
    # Ligans målnivå och andel oavgjort vid 55:00 över den SENASTE perioden (kortare halveringstid än
    # lagens styrka): faktiskt / modellens egen förväntan på samma träningsmatcher.
    level, tie_factor, one_factor = 1.0, 1.0, 1.0
    if params.level_half_life_days or params.tie_half_life_days:
        lam = [(_raw_lam(params.model, coef, r["home"], r["away"], r["starters"]["away"], True),
                _raw_lam(params.model, coef, r["away"], r["home"], r["starters"]["home"], False)) for r in train]
        if params.level_half_life_days:
            wl = 0.5 ** (age / params.level_half_life_days)
            level = float(sum(w * sum(r["base"]) for w, r in zip(wl, train)) / sum(w * (a + b) for w, (a, b) in zip(wl, lam)))
            level = min(max(level, 0.85), 1.15)
        if params.tie_half_life_days:
            # Ledande lag drar ner tempot hela matchen ("score effects") - marginalen vid 55:00 är mer
            # hoptryckt än oberoende Poisson ger. Faktorerna = faktisk / förväntad andel oavgjort resp.
            # enmålsledning (tidsviktat); övriga ställningar skalas implicit via normeringen.
            wt = 0.5 ** (age / params.tie_half_life_days)
            p01 = [_p_margin01(a * level, b * level) for a, b in lam]
            act0 = sum(w for w, r in zip(wt, train) if r["base"][0] == r["base"][1])
            act1 = sum(w for w, r in zip(wt, train) if abs(r["base"][0] - r["base"][1]) == 1)
            pred0 = sum(w * p[0] for w, p in zip(wt, p01))
            pred1 = sum(w * p[1] for w, p in zip(wt, p01))
            tie_factor = min(max(act0 / pred0, 0.8), 1.3) if pred0 > 0 else 1.0
            one_factor = min(max(act1 / pred1, 0.8), 1.3) if pred1 > 0 else 1.0
    starts: dict[str, dict[int, int]] = {}
    for r in sorted(train, key=lambda r: r["start_utc"], reverse=True):
        for side in ("home", "away"):
            team = r[side]
            d = starts.setdefault(team, {})
            if sum(d.values()) < 20:
                g = r["starters"][side]
                d[g] = d.get(g, 0) + 1
    return FittedNhl(params=params, as_of=as_of, n_games=len(train), coef=coef,
                     late=late_table(emp, as_of, params.late_half_life_days),
                     p_ot=p_ot, p_so_home=p_so_home, level=level, tie_factor=tie_factor, one_factor=one_factor,
                     goalie_starts={t: sorted(d.items(), key=lambda kv: -kv[1]) for t, d in starts.items()})


# ------------------------------------------------------------------ exakt resultatfördelning
def _poisson_pmf(lam: float, n: int) -> np.ndarray:
    k = np.arange(n + 1)
    lam = max(lam, 1e-9)
    return np.exp(-lam + k * np.log(lam) - gammaln(k + 1))


def final_score_pmf(lam_h: float, lam_a: float, late: dict[int, np.ndarray], p_ot: float, p_so_home: float,
                    tie_factor: float = 1.0, one_factor: float = 1.0) -> np.ndarray:
    """P[hemma, borta] för SLUTRESULTATET inkl. förlängning/straffar (vinnaren +1 vid oavgjort).
    tie_factor/one_factor skalar oavgjort resp. enmålsledning vid 55:00, därefter normering."""
    nb, nl = MAX_BASE, MAX_LATE
    base = np.outer(_poisson_pmf(lam_h, nb), _poisson_pmf(lam_a, nb))
    if tie_factor != 1.0 or one_factor != 1.0:
        h, a = np.indices(base.shape)
        base[h == a] *= tie_factor
        base[np.abs(h - a) == 1] *= one_factor
    base /= base.sum()
    size = nb + nl + 2
    reg = np.zeros((size, size))
    for bh in range(nb + 1):
        for ba in range(nb + 1):
            p = base[bh, ba]
            if p < 1e-14:
                continue
            d0 = bh - ba
            t = late[min(abs(d0), 3)]
            m = t if d0 >= 0 else t.T      # rad = hemmans sena mål, kolumn = bortas
            reg[bh:bh + nl + 1, ba:ba + nl + 1] += p * m
    reg /= reg.sum()
    q_home = p_ot * (lam_h / (lam_h + lam_a)) + (1.0 - p_ot) * p_so_home
    final = reg.copy()
    for k in range(size - 1):
        p = reg[k, k]
        if p == 0.0:
            continue
        final[k, k] = 0.0
        final[k + 1, k] += p * q_home
        final[k, k + 1] += p * (1.0 - q_home)
    final[size - 1, size - 1] = 0.0      # oavgjort i hörnet: försumbart (< 1e-12), tas bort
    return final / final.sum()


@dataclass
class GameDistribution:
    pmf: np.ndarray                  # P[hemma, borta], slutresultat inkl. förlängning/straffar
    exp_base_home: float
    exp_base_away: float

    def __post_init__(self) -> None:
        n = self.pmf.shape[0]
        h, a = np.indices(self.pmf.shape)
        self._margin = {int(d): float(self.pmf[(h - a) == d].sum()) for d in range(-(n - 1), n)}
        self._total = {int(k): float(self.pmf[(h + a) == k].sum()) for k in range(2 * n - 1)}

    def _margin_total(self) -> tuple[dict[int, float], dict[int, float]]:
        return self._margin, self._total

    @property
    def p_home_win(self) -> float:
        return sum(p for d, p in self._margin.items() if d > 0)

    @property
    def expected_total(self) -> float:
        return sum(k * p for k, p in self._total.items())

    @property
    def expected_margin_home(self) -> float:
        return sum(k * p for k, p in self._margin.items())

    def h2h(self, side: Literal["a", "b"]) -> tuple[float, float]:
        p = self.p_home_win
        return (p if side == "a" else 1.0 - p), 0.0

    def spread(self, side: Literal["a", "b"], line: float) -> tuple[float, float]:
        """(P(vinst), P(push)) för sidans handikapp `line` (a = hemma, sett från sidan själv)."""
        m, _ = self._margin_total()
        win = push = 0.0
        for d, p in m.items():
            own = d if side == "a" else -d
            v = own + line
            if abs(v) < 1e-9:
                push += p
            elif v > 0:
                win += p
        return win, push

    def total(self, side: Literal["over", "under"], line: float) -> tuple[float, float]:
        _, t = self._margin_total()
        win = push = 0.0
        for k, p in t.items():
            if abs(k - line) < 1e-9:
                push += p
            elif (k > line) == (side == "over"):
                win += p
        return win, push
