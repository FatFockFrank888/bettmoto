"""Statistisk prognosmodell för NBA player props (pts, reb, ast, fg3m, pr, pa, ra, pra).

Ingen marknadsdata används någonstans - bara spelarens egna matcher och en population av andra
spelares matcher, alltid STRIKT före `as_of` (matchstart).

MODELL (varje val prövat i walk-forward-testet, src/props/backtest.py; siffror i ModelParams)
  1. Minuter (egen fördelning, en blandning av två delar):
     * "Korta" matcher = minuter < SHORT_FRAC x medianen av spelarens 20 senaste matcher (skada
       under matchen, utvisning, blowout). De gissas aldrig bort: sannolikheten för en kort match
       = spelarens egen andel krympt mot ligans andel (pseudo-antal `short_prior_games`), och
       minuterna i en kort match dras ur ligans empiriska fördelning av kvoten minuter/median.
     * Normala matcher: normalfördelning (trunkerad till [1, MAX_MINUTES]; walk-forward-PIT för
       minuterna var nära likformig, så ingen skevare form behövdes) med recency-viktat
       snitt (halveringstid `minutes_half_life` matcher, förra säsongens matcher x
       `prev_season_weight`) och spelarens spridning krympt mot ligans (pseudo-antal
       `minutes_sd_prior_games`), plus osäkerheten i själva snittet (s^2 / n_eff).
     * Vila: back-to-back-effekten på minuter skattas ur populationen (LeaguePriors) och används
       bara om `use_rest` (se ModelParams för vad testet visade).
  2. Takt per minut per statistikslag (pts, reb, ast, fg3m): recency-viktad (halveringstid per
     slag) och empirisk-Bayes-krympt mot en population av liknande spelare (samma positionsgrupp
     G/F/C om `ctx.position` finns, annars alla). Krympningens styrka = mellan-spelar-variansen
     tau^2 skattad med momentmetoden ur populationen (observerad varians minus urvalsvarians),
     inte satt för hand. Posteriorvariansen följer med som osäkerhet i takten.
  3. Fördelning: blandad Poisson. Antal | lambda ~ Poisson(lambda), lambda = minuter x takt x G,
     där G är en matchmultiplikator med väntevärde 1 och varians exp(sigma^2) - 1 (lognormal,
     gamma eller normal per slag - gamma ger negativ binomial; familjen väljs med ML). sigma^2 =
     matchbrus (`game_sigma`/`game_var_power`, ML-skattat i walk-forward-träningen, får bero på
     spelarens nivå) + takt-osäkerheten (posteriorvarians / takt^2). G drivs av standardnormala
     Z som är korrelerade mellan slagen med en uppmätt matris (`latent_corr`, momentmetoden på
     residualerna givet faktiska minuter) - en Gauss-copula, som från 1.1 även kopplar Z till minuternas
     normalpoäng (`minutes_rate_corr`). Kombinationsmarknaderna summerar lambda draget för draget
     (samma minuter, korrelerade Z) - aldrig summerade väntevärden eller antagen oberoende.
     P(över) = snittet över dragen av Poisson-svansen (Rao-Blackwell, ingen tärningsbrus i
     utfallet), med fasta kvasislumptal (Sobol) så att samma indata alltid ger samma svar.
     Eftersom pts <= pts+reb+ast drag för drag gäller P(pra > x) >= P(pts > x) exakt.
  4. Hemma/borta och motståndare: skattas ur populationen men används bara om `use_home` /
     `use_opponent` (walk-forward-testet avgör; se ModelParams).

UNDERLAG: project_player returnerar None om spelaren har färre än MIN_GAMES matcher före as_of
(MIN_GAMES = 8 matcher med > 0 minuter). Det är ett FÖRSIKTIGHETSVAL, inte ett testat optimum:
minutfördelningens spridning och korta-match-andelen behöver några matcher, och
walk-forward-testet utvärderar bara spelare med >= 10 matcher (baslinjen "snitt av senaste 10"
kräver det), så prognoser med 8-9 matcher är INTE validerade. Spelaren måste också ha minst 3
"normala" (inte korta) matcher, annars None.

LAGKAMRATERS FRÅNVARO: teammate_adjustment (se den) skattar ur spelarens egna matcher med/utan
den frånvarande, krympt mot en populationsprior, och project_player(..., adjustment=...) flyttar
minuterna och takten. Utan adjustment är prognosen exakt densamma som förut.

KÄNDA, MEDVETNA FÖRENKLINGAR
  * Minutbegränsning efter skada modelleras inte. Lagkamraters frånvaro skattas marginellt per
    frånvarande (samspel mellan två frånvarande skattas inte, se teammate_adjustment).
  * Byter spelaren lag behandlas den gamla historiken som om den gällde det nya laget.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

import numpy as np
from scipy.special import gammaincinv, ndtr, ndtri
from scipy.stats import qmc

from src.props.nba_stats import PlayerGame

MODEL_VERSION = "nba-props-pln-1.1"

STATS: tuple[str, ...] = ("pts", "reb", "ast", "fg3m")
MARKETS: dict[str, tuple[str, ...]] = {
    "pts": ("pts",), "reb": ("reb",), "ast": ("ast",), "fg3m": ("fg3m",),
    "pr": ("pts", "reb"), "pa": ("pts", "ast"), "ra": ("reb", "ast"), "pra": ("pts", "reb", "ast"),
}
POSITION_GROUPS = ("G", "F", "C")
MIN_GAMES = 8
MAX_MINUTES = 53.0          # 48 + en förlängning; fler minuter förekommer knappt
TRAIL_GAMES = 20            # "typiska minuter" = medianen av de 20 senaste matcherna
PRIOR_WINDOW_GAMES = 60     # populationens takter skattas på varje spelares 60 senaste matcher
PRIOR_MIN_MINUTES = 200.0   # spelare med mindre speltid ingår inte i takt-populationen
CDF_NODES = 256             # kvantilgrupper i blandningens CDF (se PlayerProjection._cdf_table)
P_EPS = 1e-6                # sannolikheter klipps till [P_EPS, 1-P_EPS] (strikt mellan 0 och 1)
NORMAL_FLOOR = 1e-3         # golv för den normala multiplikatorn (se multiplier)
_ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class ModelParams:
    """Hyperparametrar. Standardvärdena är SKATTADE på den äldre delen av walk-forward-datat
    (speldagar 2025-10-21 .. 2026-01-31, 5 327 spelarmatcher; scripts/props_backtest.py --fit
    reproducerar dem). Testdelen har inte påverkat något val. Vad som prövades:
      * minuter (CRPS, koordinatvis sökning i två varv): halveringstid 3 matcher (prövat 1.5-40),
        förra säsongen ovägd (1.0/0.5/0.25 gav identisk CRPS), spridningens pseudo-antal 5
        (0-50), korta matcher < 0.4 x median (0.35-0.7), pseudo-antal för kort-andelen 5
        (2.5-640), vila AV (b2b-faktorn försämrade CRPS 3.0821 -> 3.0852);
      * takt (ML givet faktiska minuter, per slag): halveringstid pts 25 / reb 40 / ast 15 /
        fg3m 15 matcher (prövat 5-100), multiplikator NORMAL för pts/reb och lognormal för
        ast/fg3m (1.1: familjen "normal" tillagd i ML-valet; pts +61.7 i log-likelihood mot gamma,
        reb +0.1 = i praktiken lika), bruset växer linjärt (b = 1) för pts/ast/fg3m och som
        mu^1.5 för reb;
      * positionsgrupper PÅ (utan: log-lik -3.3), hemma/borta AV (log-lik -3.2 med),
        motståndarfaktor PÅ (+56 i log-likelihood på 5 327 matcher), förra säsongens takt
        nedvägd 0.5: ingen skillnad -> AV;
      * 1.1: korrelationen minuter-takt (minutes_rate_corr, momentmetoden, fit_minutes_rate_corr).
    Ett tillägg tas med bara om log-likelihood förbättras med > 2.
    Version 1.1 (2026-11-30) rättar den för smala vänstersvansen för pts/pr/pa/pra: walk-forward-
    testet (oförändrad tidsdelning) gav log-loss -0.0006 +- 0.0002 över alla marknader mot 1.0
    (pts -0.0014 +- 0.0005, pa -0.0012 +- 0.0004, pra -0.0012 +- 0.0004, pr -0.0007 +- 0.0004)
    och PIT för pts: nedersta decilen 12.8 % -> 11.7 %, cov80 0.769 -> 0.786, chi2 144 -> 43.
    En omkörning av --fit ger nu short_prior_games 10 (CRPS 3.0817 mot 3.0821 för 5, en skillnad
    på 0.01 %); 5 behålls så att 1.1 bara skiljer sig från 1.0 i taktdelen."""
    minutes_half_life: float = 3.0
    prev_season_weight: float = 1.0
    rate_prev_season_weight: float = 1.0
    short_frac: float = 0.4
    short_prior_games: float = 5.0
    minutes_sd_prior_games: float = 5.0
    rate_half_life: Mapping[str, float] = field(default_factory=lambda: {"pts": 25.0, "reb": 40.0,
                                                                         "ast": 15.0, "fg3m": 15.0})
    # Matchbrus i lambda: sigma^2(mu) = log(1 + (exp(s0^2) - 1) (mu / 10)^(b - 2)), där mu = takt x
    # förväntade minuter, s0 = game_sigma (brus vid mu = 10) och b = game_var_power. Det ger
    # extra varians a mu^b: b = 2 = fast sigma (klassisk Poisson-lognormal), b = 1 = varians
    # linjär i mu (som poäng, där korgar är värda 2-3 poäng). b och s0 skattas med ML per slag.
    game_sigma: Mapping[str, float] = field(default_factory=lambda: {"pts": 0.34, "reb": 0.08,
                                                                     "ast": 0.04, "fg3m": 0.08})
    game_var_power: Mapping[str, float] = field(default_factory=lambda: {"pts": 1.0, "reb": 1.5,
                                                                         "ast": 1.0, "fg3m": 1.0})
    # Latent korrelation (ordning pts, reb, ast, fg3m), momentmetoden på träningsresidualerna.
    # pts-fg3m slår i taket 0.99 (trepoängare ÄR poäng); reb-ast 0.94 är högt men verkar i en
    # liten latent spridning (s0 0.04-0.08), så den påverkar ra-marknaden måttligt.
    latent_corr: tuple[tuple[float, ...], ...] = ((1.0, 0.237, -0.161, 0.99), (0.237, 1.0, 0.937, -0.079),
                                                  (-0.161, 0.937, 1.0, -0.089), (0.99, -0.079, -0.089, 1.0))
    # Multiplikatorns fördelningsfamilj per slag ("lognormal"/"gamma"/"normal"), vald med ML i träningen.
    multiplier: Mapping[str, str] = field(default_factory=lambda: {"pts": "normal", "reb": "normal",
                                                                   "ast": "lognormal", "fg3m": "lognormal"})
    # Latent korrelation mellan minuternas normalpoäng och slagens Z (Gauss-copula; 0 = oberoende,
    # som i 1.0). Momentmetoden på träningsdelen: en match med fler minuter än väntat är också en
    # bättre match per minut (pts 0.14) - det tjockar båda svansarna för pts och kombinationerna.
    # fg3m 0.28 krockar med pts-fg3m 0.99; matrisen görs positivt semidefinit (_psd_cholesky).
    minutes_rate_corr: Mapping[str, float] = field(default_factory=lambda: {"pts": 0.142, "reb": 0.046,
                                                                            "ast": 0.004, "fg3m": 0.284})
    use_position_groups: bool = True
    use_rest: bool = False
    use_home: bool = False
    use_opponent: bool = True
    opponent_prior_count: float = 200.0
    n_draws_log2: int = 11       # 2048 kvasislumpdrag
    teammate: "TeammateParams" = field(default_factory=lambda: TeammateParams())


@dataclass(frozen=True)
class TeammateParams:
    """Lagkamraters frånvaro (teammate_adjustment). Priorerna är SKATTADE på träningsdelen
    (speldagar före 2026-02-01) ur alla par (målspelare T, lagkamrat A med >= 20 minuter i
    snitt) i walk-forward-datasetet; `scripts/props_backtest.py --fit-teammates` reproducerar dem.
    Testdelen har inte påverkat något val.

      * Minuter: T:s förändring i normala minuter utan A ~ N(prior, tau^2), prior =
        c0 + c1 x A:s minuter + c2 x T:s minuter (med A), viktad minsta kvadrat; tau^2 med
        Paule-Mandel (momentmetoden: observerad spridning mellan paren minus urvalsvariansen).
      * Takt: log(takt utan A / takt med A) per slag ~ N(prior, rate_tau2), prior = b0 + b1 x A:s
        volym i slaget (A:s takt per minut i hans PRIOR_WINDOW_GAMES senaste matcher x hans minuter i
        med-matcherna, dvs vad han brukar producera per match), samma metod. Volymen var tydligt
        signifikant för pts/reb/ast på träningsdelen (en frånvarande passningsspelare höjer
        lagkamraternas assisttakt mest), inte för fg3m. tau^2 = 0 betyder att datan inte visar
        någon skillnad MELLAN spelare utöver slumpen -> full krympning mot priorn (ett datautfall).
      * minutes_scale/rate_scale: kalibrering av effektens storlek (1 = som skattat). Par-
        skattningen är marginell - "utan A" innehåller ofta matcher där även B saknades (frånvaro
        samvarierar: vila, sena säsongen) och T:s rollutveckling över tiden - så den rena
        effekten överskattas när bara A saknas. Skalorna väljs på träningsdelens frånvaromatcher
        (rate_scale per slag, på slagets egen marknad).
      * min_without/min_with, use_prior_unquantified, skalorna och max_total_minutes_delta valdes
        på träningsdelens frånvaromatcher (log-loss över alla marknader resp. minut-CRPS;
        backtest.fit_teammate_params, två varv för skalorna och priorvalet). På träningsdelen
        (3 226 frånvaromål) sänkte valet log-loss 0.6595 -> 0.6547 och minut-CRPS 3.090 -> 3.043.
        Priorn för okvantifierade frånvarande hjälpte först när effekten var skalad (0.5)."""
    min_without: int = 5
    min_with: int = 5
    # 654 par: T:s minuter utan A = 7.68 + 0.021 x A:s minuter - 0.240 x T:s minuter (SE 1.09 /
    # 0.030 / 0.024; A:s egna minuter spelar alltså knappt roll bland rotationsspelare >= 20 min,
    # T:s utrymme gör det: T 20 min -> +2.9, T 34 min -> -0.4). tau^2 3.27 (SD 1.8 min mellan par).
    minutes_coef: tuple[float, float, float] = (7.6822, 0.0214, -0.2397)
    minutes_tau2: float = 3.271
    rate_coef: Mapping[str, tuple[float, float]] = field(default_factory=lambda: {
        "pts": (-0.04301, 0.00627), "reb": (-0.05302, 0.01476), "ast": (-0.07716, 0.03636),
        "fg3m": (0.0837, 0.00627)})
    rate_tau2: Mapping[str, float] = field(default_factory=lambda: {"pts": 0.00609, "reb": 0.0, "ast": 0.00604,
                                                                    "fg3m": 0.00675})
    # = LeaguePriors.dispersion på träningsdelen (urvalsvariansen i log-takten = dispersion / antal)
    rate_dispersion: Mapping[str, float] = field(default_factory=lambda: {"pts": 2.0932, "reb": 1.028, "ast": 1.0,
                                                                          "fg3m": 1.0142})
    use_prior_unquantified: bool = True
    max_total_minutes_delta: float = 6.0
    minutes_scale: float = 0.5
    # fg3m 0: varje skala > 0 försämrade fg3m-marknaden på träningsdelen -> ingen taktjustering där
    rate_scale: Mapping[str, float] = field(default_factory=lambda: {"pts": 0.5, "reb": 0.75, "ast": 0.5,
                                                                     "fg3m": 0.0})


DEFAULT_PARAMS = ModelParams()


@dataclass(frozen=True)
class PropContext:
    as_of: datetime                 # matchstart (UTC); historiken MÅSTE ligga strikt före
    home: bool
    team_id: str
    opp_id: str
    rest_days: Optional[int]        # hela vilodagar före matchen (0 = back-to-back), None = okänt
    position: Optional[str] = None  # ESPN:s positionsförkortning (G/F/C/PG/SF ...), för priors


@dataclass(frozen=True)
class LeaguePriors:
    """Populationspriors skattade ur riktiga matcher före `as_of` (build_league_priors)."""
    as_of: datetime
    n_players: int
    n_games: int
    rate_mean: Mapping[str, Mapping[str, float]]     # grupp ("ALL"/G/F/C) -> slag -> takt/minut
    rate_tau2: Mapping[str, Mapping[str, float]]     # grupp -> slag -> mellan-spelar-varians
    dispersion: Mapping[str, float]                  # slag -> varians/medel per match (Poisson = 1)
    minutes_sd: float                                # sammanvägd SD för normala matcher
    short_rate: float                                # andel korta matcher
    short_ratio_q: tuple[float, ...]                 # kvantiler (2.5 %-steg) av minuter/median i korta
    rest_minutes_factor: Mapping[int, float]         # 0 = b2b, 1, 2 = 2+ vilodagar
    home_factor: Mapping[str, tuple[float, float]]   # slag -> (hemma, borta) takt-faktor
    opp_factor: Mapping[str, Mapping[str, float]]    # motståndare -> slag -> faktor (1 = snitt)


# ------------------------------------------------------------------------------------ hjälp


def game_day_et(dt: datetime) -> "datetime.date":
    """Matchens speldag i ET (en kvällsmatch 19:00 ET ligger efter midnatt UTC). Används ENDAST
    för vilodagsräkning, aldrig för lagring - samma undantag som main.py:_nba_game_day."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_ET).date()


def season_of(dt: datetime) -> int:
    """ESPN:s säsongsår: 2025-26 -> 2026 (säsongen startar i oktober)."""
    d = game_day_et(dt)
    return d.year + 1 if d.month >= 8 else d.year


def rest_days_before(history: Sequence[PlayerGame], as_of: datetime) -> Optional[int]:
    """Hela vilodagar mellan spelarens senaste match före as_of och matchen (0 = back-to-back)."""
    prev = [g for g in history if g.date < as_of]
    if not prev:
        return None
    return max(0, (game_day_et(as_of) - game_day_et(prev[-1].date)).days - 1)


def _rest_bucket(rest: Optional[int]) -> Optional[int]:
    return None if rest is None else min(int(rest), 2)


def position_group(pos: Optional[str]) -> Optional[str]:
    if not pos:
        return None
    p = pos.upper()
    if p.endswith("C"):
        return "C"
    if p in ("PG", "SG", "G"):
        return "G"
    if p in ("SF", "PF", "F"):
        return "F"
    return None


def _stat(g: PlayerGame, s: str) -> int:
    return int(getattr(g, s))


def _wquantile(x: np.ndarray, w: np.ndarray, q: float) -> float:
    o = np.argsort(x)
    cw = np.cumsum(w[o])
    return float(x[o][min(len(x) - 1, int(np.searchsorted(cw, q * cw[-1])))])


@lru_cache(maxsize=4)
def _base_draws(log2n: int) -> np.ndarray:
    """Fasta kvasislumptal (scramblad Sobol, fast frö): kolumner = [kort?, kortkvot, minuter, Z x4]."""
    u = qmc.Sobol(d=3 + len(STATS), scramble=True, seed=20261130).random_base2(log2n)
    return np.clip(u, 1e-9, 1 - 1e-9)


def _psd_cholesky(corr: Sequence[Sequence[float]]) -> np.ndarray:
    c = np.array(corr, dtype=float)
    c = (c + c.T) / 2
    vals, vecs = np.linalg.eigh(c)
    vals = np.clip(vals, 1e-6, None)
    c = vecs @ np.diag(vals) @ vecs.T
    d = np.sqrt(np.diag(c))
    c = c / np.outer(d, d)
    return np.linalg.cholesky(c)


# ---------------------------------------------------------------------------------- priors


def _trailing_ratios(games: Sequence[PlayerGame]) -> list[tuple[int, float, float, Optional[int]]]:
    """(index, minuter/median(20 föregående), avvikelse från snittet av föregående normala, vila)
    per match med minst 5 föregående matcher. Helt kausalt inom spelarens egen historik."""
    out = []
    mins = [g.minutes for g in games]
    for i in range(5, len(games)):
        prev = mins[max(0, i - TRAIL_GAMES):i]
        med = float(np.median(prev))
        if med <= 0:
            continue
        rest = max(0, (game_day_et(games[i].date) - game_day_et(games[i - 1].date)).days - 1)
        out.append((i, mins[i] / med, mins[i] - float(np.mean(prev)), rest))
    return out


def build_league_priors(histories: Mapping[str, Sequence[PlayerGame]], as_of: datetime,
                        positions: Optional[Mapping[str, Optional[str]]] = None,
                        params: ModelParams = DEFAULT_PARAMS) -> Optional[LeaguePriors]:
    """Skattar populationspriors ur alla spelares matcher STRIKT före as_of. None om underlaget
    är för litet (färre än 20 spelare med PRIOR_MIN_MINUTES minuter)."""
    positions = positions or {}
    groups_r: dict[str, list[tuple[float, float, dict[str, float]]]] = {}  # grupp -> (E, x per slag)
    disp_num = {s: 0.0 for s in STATS}
    disp_den = {s: 0.0 for s in STATS}
    ratios: list[float] = []
    devs: list[float] = []
    rest_ratio: dict[int, list[float]] = {0: [], 1: [], 2: []}
    home_x = {s: [0.0, 0.0, 0.0, 0.0] for s in STATS}   # hemma x, hemma e, borta x, borta e
    opp_x: dict[str, dict[str, list[float]]] = {}
    n_games = n_players = 0
    for pid, hist in histories.items():
        games = [g for g in hist if g.date < as_of and g.minutes > 0]
        if not games:
            continue
        n_games += len(games)
        for _, ratio, dev, rest in _trailing_ratios(games):
            if ratio < params.short_frac:
                ratios.append(ratio)
            else:
                devs.append(dev)
                rest_ratio[min(rest, 2)].append(ratio)
        win = games[-PRIOR_WINDOW_GAMES:]
        e = sum(g.minutes for g in win)
        if e < PRIOR_MIN_MINUTES:
            continue
        n_players += 1
        xs = {s: float(sum(_stat(g, s) for g in win)) for s in STATS}
        grp = position_group(positions.get(pid))
        for key in ("ALL",) + ((grp,) if grp else ()):
            groups_r.setdefault(key, []).append((e, xs))
        for s in STATS:
            r = xs[s] / e
            for g in win:
                mu = r * g.minutes
                x = _stat(g, s)
                disp_num[s] += (x - mu) ** 2
                disp_den[s] += mu
                h = home_x[s]
                if g.home:
                    h[0] += x
                    h[1] += mu
                else:
                    h[2] += x
                    h[3] += mu
                if (as_of - g.date) <= timedelta(days=120):
                    ox = opp_x.setdefault(g.opp_id, {}).setdefault(s, [0.0, 0.0])
                    ox[0] += x
                    ox[1] += mu
    if n_players < 20 or len(devs) < 50:
        return None
    dispersion = {s: max(1.0, disp_num[s] / disp_den[s]) if disp_den[s] > 0 else 1.0 for s in STATS}
    rate_mean: dict[str, dict[str, float]] = {}
    rate_tau2: dict[str, dict[str, float]] = {}
    for key, rows in groups_r.items():
        if len(rows) < 8:
            continue
        E = np.array([r[0] for r in rows])
        rate_mean[key], rate_tau2[key] = {}, {}
        for s in STATS:
            X = np.array([r[1][s] for r in rows])
            m = float(X.sum() / E.sum())
            obs_var = float(np.var(X / E, ddof=1))
            samp_var = float(np.mean(dispersion[s] * m / E))
            rate_mean[key][s] = m
            rate_tau2[key][s] = max(obs_var - samp_var, (0.05 * m) ** 2)
    all_rest = [r for v in rest_ratio.values() for r in v]
    base = float(np.mean(all_rest))
    rest_f = {b: (float(np.mean(v)) / base if len(v) >= 30 else 1.0) for b, v in rest_ratio.items()}
    home_f = {}
    for s in STATS:
        hx, he, ax, ae = home_x[s]
        tot = (hx + ax) / (he + ae) if he + ae > 0 else 1.0
        home_f[s] = ((hx / he) / tot if he > 0 else 1.0, (ax / ae) / tot if ae > 0 else 1.0)
    k = params.opponent_prior_count
    opp_f = {o: {s: (v[0] + k) / (v[1] + k) for s, v in d.items()} for o, d in opp_x.items()}
    short_q = tuple(float(q) for q in np.quantile(ratios, np.linspace(0.0125, 0.9875, 40))) if len(ratios) >= 20 \
        else tuple(float(q) for q in np.linspace(0.05, params.short_frac, 40))
    n_class = len(ratios) + len(devs)
    return LeaguePriors(as_of=as_of, n_players=n_players, n_games=n_games, rate_mean=rate_mean,
                        rate_tau2=rate_tau2, dispersion=dispersion, minutes_sd=float(np.std(devs)),
                        short_rate=len(ratios) / n_class, short_ratio_q=short_q,
                        rest_minutes_factor=rest_f, home_factor=home_f, opp_factor=opp_f)


# Reserv-priors när ingen LeaguePriors skickas in: SKATTADE med build_league_priors (DEFAULT_PARAMS)
# på hela walk-forward-datasetet (178 spelare, 15 889 matcher 2025-10-21 .. 2026-11-30). Saknar
# motståndarfaktorer (de åldras snabbt) - då blir faktorn 1. Bygg hellre en färsk
# build_league_priors i drift.
DEFAULT_PRIORS = LeaguePriors(
    as_of=datetime(2026, 11, 30, 12, tzinfo=timezone.utc), n_players=178, n_games=15889,
    rate_mean={"ALL": {"pts": 0.51661, "reb": 0.17679, "ast": 0.11943, "fg3m": 0.05796},
               "G": {"pts": 0.51938, "reb": 0.13446, "ast": 0.13935, "fg3m": 0.0666},
               "F": {"pts": 0.51633, "reb": 0.1922, "ast": 0.09957, "fg3m": 0.05633},
               "C": {"pts": 0.50628, "reb": 0.29897, "ast": 0.10277, "fg3m": 0.0281}},
    rate_tau2={"ALL": {"pts": 0.0188, "reb": 0.00553, "ast": 0.00306, "fg3m": 0.000783},
               "G": {"pts": 0.0208, "reb": 0.00144, "ast": 0.00324, "fg3m": 0.000622},
               "F": {"pts": 0.0186, "reb": 0.00384, "ast": 0.00196, "fg3m": 0.000675},
               "C": {"pts": 0.0135, "reb": 0.00435, "ast": 0.00309, "fg3m": 0.000535}},
    dispersion={"pts": 2.26325, "reb": 1.06498, "ast": 1.09719, "fg3m": 1.03838}, minutes_sd=5.736,
    short_rate=0.0189,
    short_ratio_q=(0.052, 0.077, 0.09, 0.105, 0.114, 0.129, 0.137, 0.145, 0.167, 0.174, 0.182, 0.192, 0.206,
                   0.215, 0.222, 0.232, 0.235, 0.242, 0.25, 0.256, 0.261, 0.267, 0.273, 0.28, 0.292, 0.302,
                   0.308, 0.314, 0.32, 0.332, 0.333, 0.333, 0.35, 0.353, 0.357, 0.364, 0.371, 0.377, 0.387,
                   0.393),
    rest_minutes_factor={0: 1.01608, 1: 1.00234, 2: 0.98628},
    home_factor={"pts": (1.0066, 0.9933), "reb": (0.9941, 1.0059), "ast": (1.004, 0.9959),
                 "fg3m": (1.0156, 0.9842)},
    opp_factor={})


# ------------------------------------------------------------------------------ projektion


@dataclass(frozen=True)
class PlayerProjection:
    model_version: str
    as_of: datetime
    n_games: int
    minutes_mean: float
    minutes_sd: float
    p_short: float
    rate: Mapping[str, float]          # krympt takt per minut
    _lam: Mapping[str, np.ndarray] = field(repr=False)   # marknad -> lambda per drag
    _cdf: dict = field(default_factory=dict, repr=False, compare=False)

    def _cdf_table(self, market: str) -> Optional[np.ndarray]:
        """Blandningens CDF, P(X <= k) för k = 0..K, där X | lambda ~ Poisson(lambda) och lambda
        dras (Rao-Blackwell: snittet av exakta Poisson-CDF:er, ingen tärningsbrus). K täcker
        all massa utom < 1e-12."""
        if market in self._cdf:
            return self._cdf[market]
        lam = self._lam.get(market)
        if lam is None:
            return None
        # Kvantisering: de sorterade dragen slås ihop i CDF_NODES lika stora kvantilgrupper (snitt
        # per grupp). Poisson-CDF:en är slät i lambda, så felet är litet (mätt mot exakt snitt över alla
        # 2048 drag på riktiga spelare: medel 3e-5, 99:e percentil 2e-4, max 2e-3 i P),
        # och eftersom lambda_pra >= lambda_pts drag för drag dominerar även de sorterade
        # gruppsnitten - P(pra > x) >= P(pts > x) gäller fortfarande exakt.
        lam = np.sort(lam)
        if len(lam) % CDF_NODES == 0 and len(lam) > CDF_NODES:
            lam = lam.reshape(CDF_NODES, -1).mean(axis=1)
        top = float(lam.max())
        kmax = int(top + 12.0 * math.sqrt(top) + 20)
        pmf = np.empty((len(lam), kmax + 1))
        pmf[:, 0] = np.exp(-lam)
        for j in range(1, kmax + 1):
            pmf[:, j] = pmf[:, j - 1] * lam / j
        tab = np.minimum(np.cumsum(pmf.mean(axis=0)), 1.0)
        self._cdf[market] = tab
        return tab

    def p_over(self, market: str, line: float) -> Optional[float]:
        """P(utfall > line). Linjerna är x.5 (ingen push); för en heltalslinje är det P(X > line),
        push-massan räknas inte. Klipps till [P_EPS, 1 - P_EPS]. None för okänd marknad eller
        negativ/ogiltig linje."""
        if line is None or not math.isfinite(line) or line < 0:
            return None
        c = self.cdf(market, math.floor(line))
        return None if c is None else min(1 - P_EPS, max(P_EPS, 1.0 - c))

    def cdf(self, market: str, k: int) -> Optional[float]:
        """P(utfall <= k), oklippt (för PIT/täckning)."""
        tab = self._cdf_table(market)
        if tab is None:
            return None
        if k < 0:
            return 0.0
        return float(tab[k]) if k < len(tab) else 1.0

    def mean(self, market: str) -> Optional[float]:
        lam = self._lam.get(market)
        return None if lam is None else float(lam.mean())

    def sd(self, market: str) -> Optional[float]:
        """Total SD: Var = E[lambda] + Var(lambda) (Poisson-blandning)."""
        lam = self._lam.get(market)
        return None if lam is None else float(math.sqrt(lam.mean() + lam.var()))


def game_noise_var(params: ModelParams, s: str, mu_ref):
    """Matchbrusets varians i log-lambda för slaget s vid förväntat antal mu_ref (se ModelParams)."""
    a = math.expm1(params.game_sigma[s] ** 2)
    return np.log1p(a * np.power(np.maximum(mu_ref, 1e-3) / 10.0, params.game_var_power[s] - 2.0))


def multiplier(family: str, sigma: float, z: np.ndarray) -> np.ndarray:
    """Matchens multiplikator på lambda (väntevärde 1) ur standardnormala z (Gauss-copula, så att
    korrelationen mellan slagen följer med). Variansen är exp(sigma^2) - 1 i båda familjerna:
      * "lognormal": exp(sigma z - sigma^2/2) (Poisson-lognormal, högerskev);
      * "gamma": Gamma(k, 1/k), k = 1/(exp(sigma^2) - 1) (Poisson-gamma = negativ binomial,
        mindre högerskev än lognormal vid samma varians);
      * "normal": max(1 + c z, NORMAL_FLOOR), c = sqrt(exp(sigma^2) - 1) (symmetrisk, ingen extra
        högerskevhet alls; golvet håller lambda positiv och flyttar väntevärdet < 1 % i de
        brusigaste fallen). Poäng kommer i 2-3-poängsklumpar, så överspridningen är till stor del
        en SKALeffekt, inte variation i lambda - gamma/lognormal gav då för tunn vänstersvans
        (PIT givet faktiska minuter: 11.2 % av utfallen i nedersta decilen, 8.6 % i översta)."""
    if family == "normal":
        return np.maximum(1.0 + math.sqrt(math.expm1(sigma ** 2)) * z, NORMAL_FLOOR)
    if family == "gamma":
        c2 = math.expm1(sigma ** 2)
        if c2 < 1e-10:
            return np.ones_like(z)
        k = 1.0 / c2
        return gammaincinv(k, np.clip(ndtr(z), 1e-12, 1 - 1e-12)) / k
    return np.exp(sigma * z - 0.5 * sigma ** 2)


def _weights(n: int, half_life: float) -> np.ndarray:
    age = np.arange(n - 1, -1, -1, dtype=float)
    return np.power(0.5, age / max(half_life, 1e-6))


@dataclass(frozen=True)
class _MinutesPart:
    draws: np.ndarray       # minuter per drag
    typical: float
    mu_normal: float
    sd_normal: float
    p_short: float


def _minutes_part(games: Sequence[PlayerGame], ctx: PropContext, pri: LeaguePriors,
                  params: ModelParams, minutes_delta: float = 0.0) -> Optional[_MinutesPart]:
    n = len(games)
    mins = np.array([g.minutes for g in games], dtype=float)
    cur_season = season_of(ctx.as_of)
    season_w = np.array([1.0 if season_of(g.date) == cur_season else params.prev_season_weight
                         for g in games])
    w_m = _weights(n, params.minutes_half_life) * season_w
    typical = float(np.median(mins[-TRAIL_GAMES:]))
    if typical <= 0:
        return None
    short = mins < params.short_frac * typical
    normal = ~short
    if normal.sum() < 3:
        return None
    wn = w_m[normal]
    mu_n = float(np.sum(wn * mins[normal]) / wn.sum())
    var_n = float(np.sum(wn * (mins[normal] - mu_n) ** 2) / wn.sum())
    n_eff = float(wn.sum() ** 2 / np.sum(wn ** 2))
    k0 = params.minutes_sd_prior_games
    s2 = (n_eff * var_n + k0 * pri.minutes_sd ** 2) / (n_eff + k0)
    sd_m = math.sqrt(max(s2, 0.25) * (1.0 + 1.0 / n_eff))
    if params.use_rest and (b := _rest_bucket(ctx.rest_days)) is not None:
        mu_n *= pri.rest_minutes_factor.get(b, 1.0)
    if minutes_delta:   # lagkamraters frånvaro (TeammateAdjustment); 0 = exakt som utan justering
        mu_n = min(max(mu_n + minutes_delta, 1.0), MAX_MINUTES)
    a = params.short_prior_games
    p_short = float((np.sum(w_m[short]) + a * pri.short_rate) / (w_m.sum() + a))
    u = _base_draws(params.n_draws_log2)
    lo, hi = ndtr((1.0 - mu_n) / sd_m), ndtr((MAX_MINUTES - mu_n) / sd_m)
    m_norm = mu_n + sd_m * ndtri(lo + (hi - lo) * u[:, 2])
    q = np.asarray(pri.short_ratio_q)
    m_short = typical * np.interp(u[:, 1] * (len(q) - 1), np.arange(len(q)), q)
    draws = np.clip(np.where(u[:, 0] < p_short, m_short, m_norm), 0.5, MAX_MINUTES)
    return _MinutesPart(draws=draws, typical=typical, mu_normal=mu_n, sd_normal=sd_m, p_short=p_short)


def _rate_part(games: Sequence[PlayerGame], ctx: PropContext, pri: LeaguePriors, params: ModelParams,
               s: str, half_life: Optional[float] = None) -> tuple[float, float]:
    """(krympt takt per minut, posteriorvarians för takten)."""
    n = len(games)
    cur_season = season_of(ctx.as_of)
    season_w = np.array([1.0 if season_of(g.date) == cur_season else params.rate_prev_season_weight
                         for g in games])
    mins = np.array([g.minutes for g in games], dtype=float)
    w = _weights(n, params.rate_half_life[s] if half_life is None else half_life) * season_w
    x = np.array([_stat(g, s) for g in games], dtype=float)
    swm = float(np.sum(w * mins))
    r_hat = float(np.sum(w * x) / swm)
    e_eff = swm ** 2 / float(np.sum(w ** 2 * mins))
    grp = position_group(ctx.position) if params.use_position_groups else None
    gkey = grp if grp in pri.rate_mean else "ALL"
    m0, tau2 = pri.rate_mean[gkey][s], pri.rate_tau2[gkey][s]
    r_post, wt, v = r_hat, 1.0, 0.0
    for _ in range(2):   # urvalsvariansen beror på (den krympta) takten själv
        v = pri.dispersion[s] * max(r_post, 0.2 * m0) / e_eff
        wt = tau2 / (tau2 + v)
        r_post = wt * r_hat + (1 - wt) * m0
    post_var = wt * v
    r_post = max(r_post, 1e-4)
    if params.use_home:
        r_post *= pri.home_factor[s][0 if ctx.home else 1]
    if params.use_opponent:
        r_post *= pri.opp_factor.get(ctx.opp_id, {}).get(s, 1.0)
    return r_post, post_var


@dataclass(frozen=True)
class TeammateAdjustment:
    """Justering av en spelares prognos när en eller flera lagkamrater saknas (teammate_adjustment).
    minutes_delta och rate_mult är ändringen RELATIVT den vanliga prognosen (som redan väger in de
    matcher spelaren spelat utan dem), inte hela med/utan-skillnaden."""
    minutes_delta: float              # förväntad ändring i normala minuter
    rate_mult: dict[str, float]       # multiplikator på takt per minut (pts, reb, ast, fg3m)
    n_without: int                    # målspelarens matcher utan ALLA de frånvarande (som tillhörde laget)
    quantified: bool                  # varje frånvarande har tillräckligt med egna med/utan-matcher
    notes: tuple[str, ...]


def neutral_adjustment(n_without: int = 0, quantified: bool = False,
                       notes: tuple[str, ...] = ()) -> TeammateAdjustment:
    return TeammateAdjustment(minutes_delta=0.0, rate_mult={s: 1.0 for s in STATS}, n_without=n_without,
                              quantified=quantified, notes=notes)


def tenures(games: Sequence[PlayerGame]) -> dict[tuple[str, int], tuple[datetime, datetime]]:
    """(lag, säsong) -> (första, sista match för laget den säsongen) ur spelarens EGNA matcher."""
    out: dict[tuple[str, int], tuple[datetime, datetime]] = {}
    for g in games:
        k = (g.team_id, season_of(g.date))
        a = out.get(k)
        out[k] = (g.date, g.date) if a is None else (min(a[0], g.date), max(a[1], g.date))
    return out


def _season_weights(games: Sequence[PlayerGame], as_of: datetime, prev_w: float) -> np.ndarray:
    cur = season_of(as_of)
    return np.array([1.0 if season_of(g.date) == cur else prev_w for g in games])


@dataclass(frozen=True)
class _AbsentEffect:
    """Ett frånvarande lagkamrats effekt på målspelaren (internt; se teammate_adjustment)."""
    name: str
    n_with: int
    n_without: int
    quantified: bool
    without_mask: np.ndarray        # per målspelarmatch: matchen räknas som "utan"
    share_minutes: float            # andel av den vanliga minutprognosens vikt som låg på med-matcher
    share_rate: Mapping[str, float]
    delta_obs: Optional[float]      # observerad minutskillnad utan - med (normala matcher)
    delta_post: float               # krympt minutskillnad (hela, före andelen)
    lr_post: Mapping[str, float]    # krympt log(takt utan / takt med)


def _absent_effect(name: str, games: Sequence[PlayerGame], normal: np.ndarray, mins: np.ndarray,
                   w_m: np.ndarray, w_r: Mapping[str, np.ndarray], absent_hist: Sequence[PlayerGame],
                   as_of: datetime, team: str, tp: TeammateParams) -> _AbsentEffect:
    ag = [h for h in absent_hist if h.date < as_of and h.minutes > 0]
    played = {h.game_id: h for h in ag}
    ten = tenures(ag)
    # A ÄR frånvarande lagkamrat nu (anroparens premiss): har han spelat för laget i år tillhör han
    # laget sedan sin senaste match fram till nu - de matcherna är "utan A", inte "efter A".
    if ag and ag[-1].team_id == team and season_of(ag[-1].date) == season_of(as_of):
        k = (team, season_of(as_of))
        ten[k] = (ten[k][0], as_of)
    # med = A spelade samma match FÖR SAMMA LAG (en match mot målspelaren är varken med eller utan)
    with_m = np.array([g.game_id in played and played[g.game_id].team_id == g.team_id for g in games], dtype=bool)
    in_ten = np.array([(iv := ten.get((g.team_id, season_of(g.date)))) is not None and iv[0] <= g.date <= iv[1]
                       for g in games], dtype=bool)
    without_m = in_ten & np.array([g.game_id not in played for g in games], dtype=bool)
    n_w, n_wo = int(with_m.sum()), int(without_m.sum())
    share_m = float(np.sum(w_m[normal & with_m]) / np.sum(w_m[normal])) if normal.any() else 0.0
    share_r = {s: float(np.sum(w_r[s][with_m] * mins[with_m]) / np.sum(w_r[s] * mins)) for s in STATS}
    a_mins = [played[g.game_id].minutes for g, w in zip(games, with_m) if w]
    m_a = float(np.mean(a_mins)) if a_mins else float(np.mean([h.minutes for h in ag[-10:]])) if ag else 0.0
    nw_norm, nwo_norm = normal & with_m, normal & without_m
    m_t = float(np.mean(mins[nw_norm])) if nw_norm.any() else float(np.mean(mins[normal])) if normal.any() else 0.0
    c0, c1, c2 = tp.minutes_coef
    prior_d = c0 + c1 * m_a + c2 * m_t
    a_win = ag[-PRIOR_WINDOW_GAMES:]
    a_min = sum(h.minutes for h in a_win)
    prior_lr = {s: tp.rate_coef[s][0] + tp.rate_coef[s][1] * (sum(_stat(h, s) for h in a_win) / a_min * m_a
                                                                if a_min > 0 else 0.0) for s in STATS}
    quant = n_wo >= tp.min_without and n_w >= tp.min_with and nw_norm.sum() >= 2 and nwo_norm.sum() >= 1
    delta_obs: Optional[float] = None
    if quant:
        a, b = mins[nw_norm], mins[nwo_norm]
        delta_obs = float(b.mean() - a.mean())
        resid = np.concatenate([a - a.mean(), b - b.mean()])
        s2 = float(np.sum(resid ** 2) / max(len(resid) - 2, 1))
        v = max(s2, 1.0) * (1.0 / len(a) + 1.0 / len(b))
        delta_post = (tp.minutes_tau2 * delta_obs + v * prior_d) / (tp.minutes_tau2 + v)
        lr_post = {}
        for s in STATS:
            xw = float(sum(_stat(g, s) for g, w in zip(games, with_m) if w)) + 0.5
            xwo = float(sum(_stat(g, s) for g, w in zip(games, without_m) if w)) + 0.5
            mw, mwo = float(mins[with_m].sum()), float(mins[without_m].sum())
            lr = math.log((xwo / mwo) / (xw / mw))
            vs = tp.rate_dispersion[s] * (1.0 / xw + 1.0 / xwo)
            t2 = tp.rate_tau2[s]
            lr_post[s] = (t2 * lr + vs * prior_lr[s]) / (t2 + vs)
    elif tp.use_prior_unquantified:
        delta_post, lr_post = prior_d, prior_lr
    else:
        delta_post, lr_post = 0.0, {s: 0.0 for s in STATS}
    return _AbsentEffect(name=name, n_with=n_w, n_without=n_wo, quantified=bool(quant), without_mask=without_m,
                         share_minutes=share_m, share_rate=share_r, delta_obs=delta_obs, delta_post=float(delta_post),
                         lr_post=lr_post)


def teammate_adjustment(target_history: Sequence[PlayerGame], absent: Mapping[str, Sequence[PlayerGame]],
                        as_of: datetime, params: ModelParams = DEFAULT_PARAMS,
                        team_id: Optional[str] = None) -> TeammateAdjustment:
    """Justering för målspelaren när lagkamraterna i `absent` ({namn: den frånvarandes EGEN gamelog})
    inte spelar. Bara matcher STRIKT före as_of används (både målspelarens och de frånvarandes).

    "Utan A" = en match där målspelaren spelade för laget och A tillhörde laget samma säsong (inom
    A:s första till sista match för laget; i innevarande säsong fram till as_of om A:s senaste
    match var för målspelarens lag, eftersom A enligt premissen är frånvarande lagkamrat nu) men
    inte spelade. Matcher innan A kom till laget eller efter att han lämnat räknas aldrig.

    Effekten per frånvarande A:
      1. Observerad skillnad utan - med: normala minuter (korta matcher, < short_frac x median,
         räknas inte, som i minutmodellen) och log(takt per minut) per slag.
      2. Krympt mot populationspriorn (TeammateParams, skattad på träningsdelen) med vikterna
         tau^2 / (tau^2 + urvalsvarians) - normal-normal empirisk Bayes.
      3. Skalad med andelen av den vanliga prognosens vikt (samma halveringstider som modellen) som
         ligger på matcher MED A: prognosen väger redan in matcherna utan honom, så bara resten av
         skillnaden läggs till (samma princip som src/models/nba_injuries.py).
    För få matcher (färre än min_without utan eller min_with med) -> quantified=False och
    effekten = populationspriorn om use_prior_unquantified, annars 0 (neutral). Ingen gissning.

    FLERA frånvarande: effekterna adderas (minuter additivt, takt multiplikativt = additivt i
    log), minutändringen begränsas till +-max_total_minutes_delta. Varje frånvarande skattas för
    sig (marginellt): samspelet mellan två frånvarande skattas inte, och taket är skyddet mot att
    summan blir orimlig. quantified = alla frånvarande är kvantifierade. n_without = matcher där
    ALLA frånvarande saknades (och tillhörde laget).

    team_id = målspelarens lag nu (standard: laget i hans senaste match före as_of)."""
    tp = params.teammate
    games = [g for g in target_history if g.date < as_of and g.minutes > 0]
    if not absent:
        return neutral_adjustment(n_without=0, quantified=True, notes=("inga frånvarande",))
    if not games:
        return neutral_adjustment(notes=("målspelaren saknar matcher före as_of",))
    team = team_id or games[-1].team_id
    n = len(games)
    mins = np.array([g.minutes for g in games], dtype=float)
    typical = float(np.median(mins[-TRAIL_GAMES:]))
    normal = mins >= params.short_frac * typical
    w_m = _weights(n, params.minutes_half_life) * _season_weights(games, as_of, params.prev_season_weight)
    sw_r = _season_weights(games, as_of, params.rate_prev_season_weight)
    w_r = {s: _weights(n, params.rate_half_life[s]) * sw_r for s in STATS}
    effects = [_absent_effect(name, games, normal, mins, w_m, w_r, hist, as_of, team, tp)
               for name, hist in sorted(absent.items())]
    delta = tp.minutes_scale * sum(e.share_minutes * e.delta_post for e in effects)
    cap = tp.max_total_minutes_delta
    capped = abs(delta) > cap
    delta = max(-cap, min(cap, delta))
    rate_mult = {s: float(math.exp(tp.rate_scale[s] * sum(e.share_rate[s] * e.lr_post[s] for e in effects)))
                 for s in STATS}
    joint = np.logical_and.reduce([e.without_mask for e in effects])
    notes = []
    for e in effects:
        obs = f"obs {e.delta_obs:+.1f}" if e.delta_obs is not None else "ej kvantifierad"
        notes.append(f"{e.name}: {e.n_without} utan / {e.n_with} med, minuter {e.delta_post:+.1f} ({obs}) "
                     f"x andel {e.share_minutes:.2f}")
    if capped:
        notes.append(f"minutändringen begränsad till +-{cap:g}")
    return TeammateAdjustment(minutes_delta=float(delta), rate_mult=rate_mult, n_without=int(joint.sum()),
                              quantified=all(e.quantified for e in effects), notes=tuple(notes))


def project_player(history: Sequence[PlayerGame], ctx: PropContext,
                   league: Optional[LeaguePriors] = None,
                   params: ModelParams = DEFAULT_PARAMS,
                   adjustment: Optional[TeammateAdjustment] = None) -> Optional[PlayerProjection]:
    """Prognos för en spelare i en match. Bara matcher STRIKT före ctx.as_of används (resten
    filtreras bort här, så en anropare kan inte läcka framtiden ens av misstag). None om färre än
    MIN_GAMES matcher finns före as_of, om spelaren har färre än 3 normala matcher, eller om
    minutdatan är trasig. `adjustment` (teammate_adjustment) flyttar de normala minuternas snitt
    och multiplicerar takten per slag; None ger exakt samma resultat som utan argumentet."""
    # En rad med 0 minuter (finns i ESPN:s gamelog, 1 av 15 890 i testdatat) är i praktiken en
    # DNP - en sådan avräknas inte som ett spel och säger inget om takten.
    games = [g for g in history if g.date < ctx.as_of and g.minutes > 0]
    if len(games) < MIN_GAMES:
        return None
    pri = league or DEFAULT_PRIORS
    mp = _minutes_part(games, ctx, pri, params, adjustment.minutes_delta if adjustment is not None else 0.0)
    if mp is None:
        return None
    rate: dict[str, float] = {}
    sig = np.empty(len(STATS))
    for i, s in enumerate(STATS):
        r_post, post_var = _rate_part(games, ctx, pri, params, s)
        if adjustment is not None:
            m = adjustment.rate_mult.get(s, 1.0)
            r_post, post_var = r_post * m, post_var * m * m   # samma relativa osäkerhet
        rate[s] = r_post
        sig[i] = math.sqrt(game_noise_var(params, s, r_post * mp.mu_normal) + post_var / r_post ** 2)
    u = _base_draws(params.n_draws_log2)
    rho_m = [float(params.minutes_rate_corr.get(s, 0.0)) for s in STATS]
    if any(rho_m):
        # Gauss-copula även mellan minuterna (kolumn 2, samma normalpoäng som minutdragningen) och
        # slagens latenta Z: en match med fler minuter än väntat är också en bättre match per minut.
        c = np.eye(len(STATS) + 1)
        c[1:, 1:] = np.array(params.latent_corr, dtype=float)
        c[0, 1:] = c[1:, 0] = rho_m
        z = (ndtri(u[:, 2:]) @ _psd_cholesky(c).T)[:, 1:]
    else:
        z = ndtri(u[:, 3:]) @ _psd_cholesky(params.latent_corr).T
    lam_stat = {s: mp.draws * rate[s] * multiplier(params.multiplier[s], sig[i], z[:, i])
                for i, s in enumerate(STATS)}
    lam = {mk: np.sum([lam_stat[s] for s in comps], axis=0) for mk, comps in MARKETS.items()}
    return PlayerProjection(model_version=MODEL_VERSION, as_of=ctx.as_of, n_games=len(games),
                            minutes_mean=float(mp.draws.mean()), minutes_sd=float(mp.draws.std()),
                            p_short=mp.p_short, rate=rate, _lam=lam)
