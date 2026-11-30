"""Walk-forward-test av NBA-propsmodellen (src/props/nba_model.py) mot naiva baslinjer.

DATA (verifierat live 2026-11-30)
  * Lagtrupper: espn_fetcher.fetch_nba_roster(team_id), ESPN:s lag-id 1-30.
  * Urval "spelare med många minuter": ESPN:s statistics/byathlete-lista sorterad på TOTALA
    minuter (`sort=general.minutes:desc`, `season=2027` = 2026-27, `season=2026` = 2025-26,
    `seasontype=2` = grundserie; ett anrop per säsong ger alla ~500-600 spelare). Per lag väljs de
    PLAYERS_PER_TEAM spelare i NUVARANDE trupp som har flest minuter (poäng = minuter i år +
    PREV_SEASON_WEIGHT x minuter förra säsongen).
  * Matcher: nba_stats.fetch_player_games(id, None) (2026-27) och (id, 2026) (2025-26).
  Allt cachas i EN JSON-fil (CACHE_FILE) - en omkörning hämtar ingenting som redan finns. Högst
  MAX_FETCHES hämtningar per körning, FETCH_PAUSE_S sekunder mellan dem.

KÄNDA BEGRÄNSNINGAR I URVALET (dokumenterade, inte bortbyggda)
  * Urvalet görs på minuter som delvis ligger i testperioden: spelare som tappade sin roll eller
    skadades länge är underrepresenterade. Det gör MINUTFÖRDELNINGEN något lättare att träffa än i
    drift. Takt-/fördelningsdelen påverkas mindre (den är villkorad på att spelaren spelar).
  * Bara matcher spelaren faktiskt spelade finns i gamelogen (en DNP ger ingen rad). Det stämmer
    med hur props avräknas: spelar spelaren inte alls återbetalas spelet.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from src.data_fetchers.espn_fetcher import fetch_nba_roster
from src.props.nba_stats import PlayerGame, fetch_player_games
from src.utils.net_utils import http_get_json

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = ROOT / "data" / "props_backtest_cache"
CACHE_FILE = CACHE_DIR / "nba_props_dataset.json"

TEAM_IDS = tuple(str(i) for i in range(1, 31))
LEADERS_URL = ("https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/statistics/byathlete"
               "?region=us&lang=en&contentorigin=espn&isqualified=false&page=1&limit=1000"
               "&sort=general.minutes:desc&season={season}&seasontype=2")
CURRENT_SEASON = 2027        # ESPN:s år för 2026-27 (verifierat: displayName "2026-27")
PREV_SEASON = 2026           # 2025-26 (verifierat: 83 matcher för 3936299)
PLAYERS_PER_TEAM = 6
PREV_SEASON_WEIGHT = 0.25    # 82 matcher förra året mot ~20 i år: väg ned förra årets total
MAX_FETCHES = 400
FETCH_PAUSE_S = 0.3


# ------------------------------------------------------------------------------------- data


def _games_to_json(games: list[PlayerGame]) -> list[dict]:
    return [{**asdict(g), "date": g.date.isoformat()} for g in games]


def _games_from_json(rows: list[dict]) -> list[PlayerGame]:
    return [PlayerGame(**{**d, "date": datetime.fromisoformat(d["date"])}) for d in rows]


def _parse_leaders(data: object) -> Optional[dict[str, float]]:
    """{espn_id: totala minuter} ur byathlete-svaret, None om det inte går att tolka."""
    if not isinstance(data, dict):
        return None
    cats = data.get("categories") or []
    general = next((c for c in cats if isinstance(c, dict) and c.get("name") == "general"), None)
    if general is None or "minutes" not in (general.get("names") or []):
        return None
    idx = general["names"].index("minutes")
    out: dict[str, float] = {}
    for a in data.get("athletes") or []:
        pid = str(((a or {}).get("athlete") or {}).get("id") or "")
        gcat = next((c for c in (a.get("categories") or []) if c.get("name") == "general"), None)
        if not pid or gcat is None:
            continue
        try:
            out[pid] = float(str(gcat["totals"][idx]).replace(",", ""))
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return out


class _Budget:
    def __init__(self, max_fetches: int, pause_s: float):
        self.left, self.pause_s, self.used = max_fetches, pause_s, 0

    def take(self) -> bool:
        if self.left <= 0:
            return False
        if self.used:
            time.sleep(self.pause_s)
        self.left -= 1
        self.used += 1
        return True


def load_dataset(cache_file: Path = CACHE_FILE, max_fetches: int = MAX_FETCHES,
                 pause_s: float = FETCH_PAUSE_S, players_per_team: int = PLAYERS_PER_TEAM,
                 fetch_json: Callable[[str], Optional[dict]] = http_get_json,
                 fetch_roster: Callable[[str], list] = fetch_nba_roster,
                 fetch_games: Callable[..., Optional[list[PlayerGame]]] = fetch_player_games) -> dict:
    """Bygger (eller fyller på) datasetet. Returnerar
    {"players": {id: {"name", "team_id", "position", "games": [PlayerGame]}}, "fetched_at", "fetches"}.
    En spelare vars hämtning misslyckas tas inte med (gissas aldrig)."""
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    raw: dict = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    raw.setdefault("rosters", {})
    raw.setdefault("leaders", {})
    raw.setdefault("gamelogs", {})
    budget = _Budget(max_fetches, pause_s)

    def save() -> None:
        raw["fetched_at"] = raw.get("fetched_at") or datetime.now(timezone.utc).isoformat()
        cache_file.write_text(json.dumps(raw), encoding="utf-8")

    for tid in TEAM_IDS:
        if tid not in raw["rosters"] and budget.take():
            roster = fetch_roster(tid)
            if roster:
                raw["rosters"][tid] = [{"id": p.player_id, "name": p.full_name, "position": p.position}
                                       for p in roster]
    for season in (CURRENT_SEASON, PREV_SEASON):
        key = str(season)
        if key not in raw["leaders"] and budget.take():
            parsed = _parse_leaders(fetch_json(LEADERS_URL.format(season=season)))
            if parsed is not None:
                raw["leaders"][key] = parsed
    save()
    cur = raw["leaders"].get(str(CURRENT_SEASON), {})
    prev = raw["leaders"].get(str(PREV_SEASON), {})
    chosen: list[tuple[str, dict]] = []
    for tid, roster in sorted(raw["rosters"].items(), key=lambda kv: int(kv[0])):
        scored = sorted(roster, key=lambda p: -(cur.get(p["id"], 0.0) + PREV_SEASON_WEIGHT * prev.get(p["id"], 0.0)))
        for p in scored[:players_per_team]:
            if cur.get(p["id"], 0.0) + prev.get(p["id"], 0.0) > 0:
                chosen.append((tid, p))
    n_new = 0
    for tid, p in chosen:
        for season in (None, PREV_SEASON):
            gkey = f"{p['id']}|{season or CURRENT_SEASON}"
            if gkey in raw["gamelogs"]:
                continue
            if not budget.take():
                break
            games = fetch_games(p["id"], season)
            if games is not None:
                raw["gamelogs"][gkey] = _games_to_json(games)
                n_new += 1
                if n_new % 20 == 0:
                    save()
    save()
    players: dict[str, dict] = {}
    for tid, p in chosen:
        k_cur, k_prev = f"{p['id']}|{CURRENT_SEASON}", f"{p['id']}|{PREV_SEASON}"
        if k_cur not in raw["gamelogs"] or k_prev not in raw["gamelogs"]:
            continue    # ofullständig spelare: tas inte med hellre än halvt
        games = _games_from_json(raw["gamelogs"][k_prev]) + _games_from_json(raw["gamelogs"][k_cur])
        games.sort(key=lambda g: g.date)
        seen: set[str] = set()
        games = [g for g in games if not (g.game_id in seen or seen.add(g.game_id))]
        # 0 minuter = i praktiken DNP (avräknas inte som ett spel): tas bort ur hela datasetet.
        games = [g for g in games if g.minutes > 0]
        players[p["id"]] = {"name": p["name"], "team_id": tid, "position": p.get("position"), "games": games}
    log.info("Dataset: %d spelare, %d hämtningar denna körning", len(players), budget.used)
    return {"players": players, "fetched_at": raw.get("fetched_at"), "fetches": budget.used}


# ------------------------------------------------------------------------------ walk-forward
#
# KAUSALITET: varje prognos för matchen games[i] får (1) spelarens matcher games[:i] (alla med
# starttid före matchen), (2) LeaguePriors byggda på ALLA spelares matcher före den speldagens
# början i ET (strängare än matchstart), (3) hyperparametrar skattade ENBART på träningsdelen
# (matcher före SPLIT_DATE) när testdelen utvärderas. Baslinjerna ser exakt samma historik.

import math as _math
from dataclasses import dataclass as _dataclass, replace as _replace
from datetime import date as _date, time as _time

import numpy as np
from scipy.optimize import brentq
from scipy.special import betainc, gammaln, ndtri, pdtr, pdtrc
from scipy.stats import nbinom

from src.props import nba_model as M

SPLIT_DATE = _date(2026, 2, 1)          # träning: speldagar före; test: från och med
LINE_OFFSETS = (-2, -1, 0, 1, 2)
BASELINE_MIN_SEASON_GAMES = 5           # säsongssnittet kräver 5 matcher i innevarande säsong
L10 = 10


@_dataclass(frozen=True)
class Target:
    pid: str
    idx: int
    day: _date
    game: PlayerGame
    ctx: M.PropContext


def _day_start_utc(day: _date) -> datetime:
    return datetime.combine(day, _time(0), tzinfo=M._ET).astimezone(timezone.utc)


def build_targets(players: dict, start: Optional[_date] = None, end: Optional[_date] = None) -> list[Target]:
    """Alla spelarmatcher med speldag i [start, end) där spelaren har minst MIN_GAMES matcher före,
    minst L10 totalt och BASELINE_MIN_SEASON_GAMES i innevarande säsong - så att modell och båda
    baslinjerna bedöms på EXAKT samma utfall."""
    out = []
    for pid, p in players.items():
        games = p["games"]
        for i, g in enumerate(games):
            day = M.game_day_et(g.date)
            if (start and day < start) or (end and day >= end) or i < max(M.MIN_GAMES, L10) or g.minutes <= 0:
                continue
            season = M.season_of(g.date)
            if sum(1 for h in games[:i] if M.season_of(h.date) == season) < BASELINE_MIN_SEASON_GAMES:
                continue
            ctx = M.PropContext(as_of=g.date, home=g.home, team_id=g.team_id, opp_id=g.opp_id,
                                rest_days=M.rest_days_before(games[:i], g.date), position=p.get("position"))
            out.append(Target(pid, i, day, g, ctx))
    out.sort(key=lambda t: (t.day, t.pid))
    return out


class PriorsCache:
    def __init__(self, players: dict):
        self.histories = {pid: p["games"] for pid, p in players.items()}
        self.positions = {pid: p.get("position") for pid, p in players.items()}
        self._c: dict = {}

    def get(self, day: _date, params: M.ModelParams) -> Optional[M.LeaguePriors]:
        key = (day, params.short_frac, params.opponent_prior_count)
        if key not in self._c:
            self._c[key] = M.build_league_priors(self.histories, _day_start_utc(day), self.positions, params)
        return self._c[key]


def market_value(g: PlayerGame, market: str) -> int:
    return sum(int(getattr(g, s)) for s in M.MARKETS[market])


def base_line(hist: list[PlayerGame], market: str) -> float:
    """"Bolagslik" linje: medianen av de 10 senaste matcherna, x.5 strax ovanför (floor + 0.5)."""
    vals = [market_value(g, market) for g in hist[-L10:]]
    return _math.floor(float(np.median(vals))) + 0.5


# ----------------------------------------------------------------------------- baslinjer


def _pois_over(lam: float, line: float) -> float:
    return float(pdtrc(_math.floor(line), max(lam, 0.05)))


def _pois_cdf(lam: float, y: int) -> float:
    return 0.0 if y < 0 else float(pdtr(y, max(lam, 0.05)))


def _nb_over(mu: float, k: float, line: float) -> float:
    """NB(medel mu, form k): P(X > floor(line)) = I_{1-p}(floor+1, k), p = k / (k + mu)."""
    mu = max(mu, 0.05)
    return float(betainc(_math.floor(line) + 1, k, mu / (k + mu)))


def _nb_cdf(mu: float, k: float, y: int) -> float:
    mu = max(mu, 0.05)
    return 0.0 if y < 0 else float(betainc(k, y + 1, k / (k + mu)))


def fit_l10_nb_shape(players: dict, targets: list[Target]) -> dict[str, float]:
    """Baslinje 2:s FASTA NB-form per marknad, ML-skattad på träningsmålen (ger baslinjen dess
    bästa möjliga form - en ärligare jämförelse än en godtycklig konstant)."""
    grid = np.geomspace(0.5, 300, 80)
    out = {}
    for mk in M.MARKETS:
        mu = np.array([max(np.mean([market_value(g, mk) for g in players[t.pid]["games"][t.idx - L10:t.idx]]), 0.05)
                       for t in targets])
        y = np.array([market_value(t.game, mk) for t in targets])
        ll = [float(np.sum(nbinom.logpmf(y, k, k / (k + mu)))) for k in grid]
        out[mk] = float(grid[int(np.argmax(ll))])
    return out


# ---------------------------------------------------------------------------------- mått


def _clip(p: np.ndarray) -> np.ndarray:
    return np.clip(p, 1e-6, 1 - 1e-6)


def log_loss(p: np.ndarray, y: np.ndarray) -> np.ndarray:
    p = _clip(p)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def brier(p: np.ndarray, y: np.ndarray) -> np.ndarray:
    return (p - y) ** 2


def block_bootstrap_se(diff: np.ndarray, days: np.ndarray, n_boot: int = 2000, seed: int = 7) -> float:
    """Standardfel för snittet av en parad skillnad, block-bootstrap över speldagar (alla
    prognoser samma dag dras tillsammans - de delar matcher och är inte oberoende)."""
    uniq, inv = np.unique(days, return_inverse=True)
    sums = np.bincount(inv, weights=diff, minlength=len(uniq))
    cnts = np.bincount(inv, minlength=len(uniq)).astype(float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(uniq), size=(n_boot, len(uniq)))
    means = sums[idx].sum(axis=1) / cnts[idx].sum(axis=1)
    return float(np.std(means, ddof=1))


def calibration_table(p: np.ndarray, y: np.ndarray) -> list[tuple[str, int, float, float]]:
    """(hink, n, snitt-p, utfallsfrekvens) i 10 %-hinkar."""
    out = []
    edges = np.linspace(0, 1, 11)
    b = np.clip(np.digitize(p, edges) - 1, 0, 9)
    for i in range(10):
        m = b == i
        if m.any():
            out.append((f"{edges[i]:.1f}-{edges[i + 1]:.1f}", int(m.sum()), float(p[m].mean()), float(y[m].mean())))
    return out


def pit_summary(lo: np.ndarray, hi: np.ndarray, seed: int = 11) -> dict[str, float]:
    """Randomiserad PIT för diskreta fördelningar: u = F(y-1) + V (F(y) - F(y-1)). Är fördelningen
    rätt är u likformig: andelen i [0.1, 0.9] ~ 0.80, i [0.25, 0.75] ~ 0.50, chi2 över 10 hinkar
    ~ 9 (df 9)."""
    rng = np.random.default_rng(seed)
    u = lo + rng.random(len(lo)) * (hi - lo)
    h = np.histogram(u, bins=10, range=(0, 1))[0]
    e = len(u) / 10
    return {"cov80": float(np.mean((u >= 0.1) & (u <= 0.9))), "cov50": float(np.mean((u >= 0.25) & (u <= 0.75))),
            "chi2": float(np.sum((h - e) ** 2 / e)), "low10": float(h[0] / len(u)), "high10": float(h[-1] / len(u))}


# ------------------------------------------------------------------------------ utvärdering


@_dataclass
class EvalResult:
    """Per (mål, marknad): utfall och P(över) för modell/baslinjer vid varje linjeförskjutning,
    plus PIT-gränser (F(y-1), F(y)) per modell."""
    market: list[str]
    day: list[_date]
    pid: list[str]
    y: list[int]
    line: list[float]                      # baslinjen (förskjutning 0)
    p: dict[str, list[list[float]]]        # modell -> [p per offset] (nan om linjen < 0.5)
    pit: dict[str, list[tuple[float, float]]]
    mean: dict[str, list[float]]


MODELS = ("model", "pois_season", "l10_nb")


def evaluate(players: dict, targets: list[Target], priors: PriorsCache, params: M.ModelParams,
             nb_shape: dict[str, float]) -> EvalResult:
    res = EvalResult([], [], [], [], [], {m: [] for m in MODELS}, {m: [] for m in MODELS}, {m: [] for m in MODELS})
    for t in targets:
        hist = players[t.pid]["games"][:t.idx]
        pri = priors.get(t.day, params)
        if pri is None:
            continue
        proj = M.project_player(hist, t.ctx, pri, params)
        if proj is None:
            continue
        season = M.season_of(t.game.date)
        cur = [g for g in hist if M.season_of(g.date) == season]
        for mk in M.MARKETS:
            y = market_value(t.game, mk)
            bl = base_line(hist, mk)
            lines = [bl + o for o in LINE_OFFSETS]
            lam_s = float(np.mean([market_value(g, mk) for g in cur]))
            mu10 = float(np.mean([market_value(g, mk) for g in hist[-L10:]]))
            k = nb_shape[mk]
            res.market.append(mk)
            res.day.append(t.day)
            res.pid.append(t.pid)
            res.y.append(y)
            res.line.append(bl)
            res.p["model"].append([proj.p_over(mk, ln) if ln >= 0.5 else np.nan for ln in lines])
            res.p["pois_season"].append([_pois_over(lam_s, ln) if ln >= 0.5 else np.nan for ln in lines])
            res.p["l10_nb"].append([_nb_over(mu10, k, ln) if ln >= 0.5 else np.nan for ln in lines])
            res.pit["model"].append((proj.cdf(mk, y - 1), proj.cdf(mk, y)))
            res.pit["pois_season"].append((_pois_cdf(lam_s, y - 1), _pois_cdf(lam_s, y)))
            res.pit["l10_nb"].append((_nb_cdf(mu10, k, y - 1), _nb_cdf(mu10, k, y)))
            res.mean["model"].append(proj.mean(mk))
            res.mean["pois_season"].append(lam_s)
            res.mean["l10_nb"].append(mu10)
    return res


def summarize(res: EvalResult, offsets: tuple[int, ...] = (0,)) -> dict[str, dict]:
    """Per marknad: n, log-loss/Brier per modell, skillnad modell - baslinje +- block-bootstrap-SE,
    kalibrering och PIT. `offsets` = vilka linjeförskjutningar som slås ihop."""
    mk_arr = np.array(res.market)
    days = np.array([d.toordinal() for d in res.day])
    y_all = np.array(res.y, dtype=float)
    line = np.array(res.line)
    P = {m: np.array(res.p[m], dtype=float) for m in MODELS}
    out: dict[str, dict] = {}
    for mk in list(M.MARKETS) + ["ALL"]:
        sel = np.ones(len(mk_arr), bool) if mk == "ALL" else mk_arr == mk
        rows_p = {m: [] for m in MODELS}
        rows_y, rows_d = [], []
        for oi, off in enumerate(LINE_OFFSETS):
            if off not in offsets:
                continue
            ok = sel & ~np.isnan(P["model"][:, oi])
            yy = (y_all[ok] > line[ok] + off).astype(float)
            for m in MODELS:
                rows_p[m].append(P[m][ok, oi])
            rows_y.append(yy)
            rows_d.append(days[ok])
        yv = np.concatenate(rows_y)
        dv = np.concatenate(rows_d)
        pv = {m: np.concatenate(rows_p[m]) for m in MODELS}
        r: dict = {"n": int(len(yv)), "base_rate": float(yv.mean()) if len(yv) else float("nan")}
        for m in MODELS:
            r[m] = {"logloss": float(log_loss(pv[m], yv).mean()), "brier": float(brier(pv[m], yv).mean())}
        for b in ("pois_season", "l10_nb"):
            dl = log_loss(pv["model"], yv) - log_loss(pv[b], yv)
            db = brier(pv["model"], yv) - brier(pv[b], yv)
            r[f"vs_{b}"] = {"d_logloss": float(dl.mean()), "se_logloss": block_bootstrap_se(dl, dv),
                            "d_brier": float(db.mean()), "se_brier": block_bootstrap_se(db, dv)}
        r["calibration"] = {m: calibration_table(pv[m], yv) for m in MODELS}
        if mk != "ALL":
            pit = {m: np.array([res.pit[m][i] for i in np.flatnonzero(sel)]) for m in MODELS}
            r["pit"] = {m: pit_summary(pit[m][:, 0], pit[m][:, 1]) for m in MODELS}
        out[mk] = r
    return out


# ------------------------------------------------------------------- skattning (träningsdel)

_GH_X, _GH_W = np.polynomial.hermite.hermgauss(32)
_GH_X, _GH_W = _GH_X * _math.sqrt(2.0), _GH_W / _math.sqrt(_math.pi)


def crps_draws(draws: np.ndarray, y: float) -> float:
    """CRPS ur dragen: E|X - y| - 0.5 E|X - X'| (strikt korrekt mått för minutfördelningen)."""
    x = np.sort(draws)
    d = len(x)
    i = np.arange(1, d + 1)
    return float(np.mean(np.abs(x - y)) - np.sum((2 * i - d - 1) * x) / d ** 2)


def minutes_crps(players: dict, targets: list[Target], priors: PriorsCache, params: M.ModelParams) -> float:
    tot, n = 0.0, 0
    for t in targets:
        pri = priors.get(t.day, params)
        mp = M._minutes_part(players[t.pid]["games"][:t.idx], t.ctx, pri, params) if pri else None
        if mp is None:
            continue
        tot += crps_draws(mp.draws, t.game.minutes)
        n += 1
    return tot / max(n, 1)


def pln_loglik(y: np.ndarray, mu: np.ndarray, var: np.ndarray) -> float:
    """Summerad log-likelihood för Poisson-lognormal med varians `var` i log-lambda (Gauss-Hermite,
    32 noder)."""
    s = np.sqrt(var)[:, None]
    lam = np.maximum(mu[:, None] * np.exp(s * _GH_X[None, :] - 0.5 * s ** 2), 1e-12)
    logp = y[:, None] * np.log(lam) - lam - gammaln(y + 1)[:, None]
    mx = logp.max(axis=1, keepdims=True)
    return float(np.sum(mx[:, 0] + np.log(np.exp(logp - mx) @ _GH_W)))


def nb_loglik(y: np.ndarray, mu: np.ndarray, var: np.ndarray) -> float:
    """Summerad log-likelihood för Poisson-gamma (= NB) där multiplikatorns varians är
    exp(var) - 1, dvs samma varians som Poisson-lognormal med log-varians `var`."""
    k = np.minimum(1.0 / np.maximum(np.expm1(var), 1e-10), 1e8)
    ll = (gammaln(y + k) - gammaln(k) - gammaln(y + 1) + k * np.log(k / (k + mu)) + y * np.log(mu / (k + mu)))
    return float(np.sum(ll))


def pnorm_loglik(y: np.ndarray, mu: np.ndarray, var: np.ndarray) -> float:
    """Summerad log-likelihood för Poisson med normal multiplikator max(1 + c x, golv),
    c = sqrt(exp(var) - 1) (samma varians som de andra familjerna; Gauss-Hermite, 32 noder)."""
    c = np.sqrt(np.expm1(var))[:, None]
    lam = np.maximum(mu[:, None] * np.maximum(1.0 + c * _GH_X[None, :], M.NORMAL_FLOOR), 1e-12)
    logp = y[:, None] * np.log(lam) - lam - gammaln(y + 1)[:, None]
    mx = logp.max(axis=1, keepdims=True)
    return float(np.sum(mx[:, 0] + np.log(np.exp(logp - mx) @ _GH_W)))


def family_loglik(family: str, y: np.ndarray, mu: np.ndarray, var: np.ndarray) -> float:
    if family == "normal":
        return pnorm_loglik(y, mu, var)
    return nb_loglik(y, mu, var) if family == "gamma" else pln_loglik(y, mu, var)


def _minutes_ref(players: dict, targets: list[Target], priors: PriorsCache, params: M.ModelParams) -> dict:
    """Förväntade normala minuter per mål (minutdelen), för matchbrusets mu-beroende."""
    out = {}
    for t in targets:
        pri = priors.get(t.day, params)
        mp = M._minutes_part(players[t.pid]["games"][:t.idx], t.ctx, pri, params) if pri else None
        if mp is not None:
            out[(t.pid, t.idx)] = mp.mu_normal
    return out


def _rate_inputs(players: dict, targets: list[Target], priors: PriorsCache, params: M.ModelParams,
                 s: str, mref: dict, half_life: Optional[float] = None
                 ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(y, mu = faktiska minuter x krympt takt, takt-osäkerhet i log-skala, mu_ref = takt x
    förväntade minuter) för slaget s. Faktiska minuter: här skattas fördelningen GIVET minuterna."""
    ys, mus, ev, refs = [], [], [], []
    for t in targets:
        pri = priors.get(t.day, params)
        key = (t.pid, t.idx)
        if pri is None or key not in mref:
            continue
        r, v = M._rate_part(players[t.pid]["games"][:t.idx], t.ctx, pri, params, s, half_life)
        ys.append(int(getattr(t.game, s)))
        mus.append(r * t.game.minutes)
        ev.append(v / r ** 2)
        refs.append(r * mref[key])
    return np.array(ys, float), np.maximum(np.array(mus), 1e-3), np.array(ev), np.array(refs)


SIGMA_GRID = np.arange(0.0, 0.801, 0.02)
POWER_GRID = (1.0, 1.25, 1.5, 1.75, 2.0)


FAMILIES = ("lognormal", "gamma", "normal")


def best_noise(s: str, y: np.ndarray, mu: np.ndarray, ev: np.ndarray, ref: np.ndarray,
               params: M.ModelParams) -> tuple[float, float, str, float]:
    """(s0, b, familj, log-likelihood) med ML över rutnätet."""
    best = (0.0, 2.0, "lognormal", -np.inf)
    for fam in FAMILIES:
        for b in POWER_GRID:
            for s0 in SIGMA_GRID:
                pp = _replace(params, game_sigma={**params.game_sigma, s: float(s0)},
                              game_var_power={**params.game_var_power, s: b})
                ll = family_loglik(fam, y, mu, M.game_noise_var(pp, s, ref) + ev)
                if ll > best[3]:
                    best = (float(s0), b, fam, ll)
    return best


def fit_latent_corr(players: dict, targets: list[Target], priors: PriorsCache,
                    params: M.ModelParams) -> tuple[tuple[float, ...], ...]:
    """Latent korrelation mellan slagen, momentmetoden: för Poisson-lognormal gäller
    Cov(Xa, Xb | minuter) = mu_a mu_b (exp(rho s_a s_b) - 1); rho löses ur den summerade
    observerade residualkovariansen (faktiska minuter, så minuternas egen samvariation räknas inte
    dubbelt - den kommer in via de dragna minuterna i modellen)."""
    mref = _minutes_ref(players, targets, priors, params)
    data = {}
    for s in M.STATS:
        y, mu, ev, ref = _rate_inputs(players, targets, priors, params, s, mref)
        data[s] = (y, mu, np.sqrt(M.game_noise_var(params, s, ref) + ev))
    k = len(M.STATS)
    c = np.eye(k)
    for i in range(k):
        for j in range(i + 1, k):
            ya, ma, sa = data[M.STATS[i]]
            yb, mb, sb = data[M.STATS[j]]
            # Spelare med en nästan-noll-takt (t.ex. trepoängare för en center) får en enorm
            # relativ osäkerhet; exp() av den svämmar över och skulle styra hela skattningen.
            # Bara observationer med log-varians < 1 i båda slagen används.
            ok = (sa ** 2 < 1.0) & (sb ** 2 < 1.0)
            ya, ma, sa, yb, mb, sb = ya[ok], ma[ok], sa[ok], yb[ok], mb[ok], sb[ok]
            obs = float(np.sum((ya - ma) * (yb - mb)))
            if params.multiplier[M.STATS[i]] == "lognormal" and params.multiplier[M.STATS[j]] == "lognormal":
                def f(rho: float) -> float:
                    return float(np.sum(ma * mb * (np.exp(rho * sa * sb) - 1.0))) - obs
                rho = brentq(f, -0.99, 0.99) if f(-0.99) < 0 < f(0.99) else (0.99 if f(0.99) < 0 else -0.99)
            else:
                # Gamma/normal-multiplikatorer via Gauss-copula: Cov(Ga, Gb) ~ rho ca cb (exakt för
                # två normala bortsett från golvet; approximation för gamma, där copulans rho och
                # Pearson-korrelationen nästan sammanfaller vid måttlig skevhet).
                ca, cb = np.sqrt(np.expm1(sa ** 2)), np.sqrt(np.expm1(sb ** 2))
                den = float(np.sum(ma * mb * ca * cb))
                rho = float(np.clip(obs / den, -0.99, 0.99)) if den > 0 else 0.0
            c[i, j] = c[j, i] = round(rho, 3)
    return tuple(tuple(float(v) for v in row) for row in c)


def fit_minutes_rate_corr(players: dict, targets: list[Target], priors: PriorsCache,
                          params: M.ModelParams) -> dict[str, float]:
    """Latent korrelation rho_s mellan minuternas överraskning och slagets matchmultiplikator,
    momentmetoden: z_m = normalpoängen av minuternas PIT (andelen minutdrag under utfallet),
    e_s = y_s - takt x faktiska minuter. Till första ordningen är E[e_s | z_m] = mu_s c_s rho_s z_m
    (c_s = multiplikatorns SD), så rho_s = sum(e_s z_m) / sum(mu_s c_s z_m^2)."""
    num = {s: 0.0 for s in M.STATS}
    den = {s: 0.0 for s in M.STATS}
    for t in targets:
        pri = priors.get(t.day, params)
        hist = [g for g in players[t.pid]["games"][:t.idx] if g.minutes > 0]
        mp = M._minutes_part(hist, t.ctx, pri, params) if pri else None
        if mp is None:
            continue
        zm = float(ndtri(np.clip(np.mean(mp.draws < t.game.minutes), 1e-3, 1 - 1e-3)))
        for s in M.STATS:
            r, v = M._rate_part(hist, t.ctx, pri, params, s)
            var = float(M.game_noise_var(params, s, r * mp.mu_normal)) + v / r ** 2
            if var >= 1.0:      # nästan-noll-takt: enorm relativ osäkerhet, styr inte skattningen
                continue
            mu = r * t.game.minutes
            num[s] += (int(getattr(t.game, s)) - mu) * zm
            den[s] += mu * _math.sqrt(_math.expm1(var)) * zm * zm
    return {s: round(float(np.clip(num[s] / den[s], -0.9, 0.9)), 3) if den[s] > 0 else 0.0 for s in M.STATS}


def fit_params(players: dict, train: list[Target], priors: PriorsCache, log_fn=print) -> tuple[M.ModelParams, dict]:
    """Väljer alla hyperparametrar på träningsmålen. Returnerar (params, beslutslogg)."""
    p = M.DEFAULT_PARAMS
    notes: dict = {}
    # 1) minuter: koordinatvis sökning på CRPS (två varv)
    grids = {"minutes_half_life": [1.5, 2.0, 3.0, 5.0, 8.0, 12.0, 20.0, 40.0],
             "prev_season_weight": [1.0, 0.5, 0.25],
             "minutes_sd_prior_games": [0.0, 5.0, 10.0, 20.0, 50.0],
             "short_prior_games": [2.5, 5.0, 10.0, 40.0, 160.0, 640.0],
             "short_frac": [0.35, 0.4, 0.5, 0.6, 0.7],
             "use_rest": [False, True]}
    for rnd in range(2):
        for name, grid in grids.items():
            scores = {v: minutes_crps(players, train, priors, _replace(p, **{name: v})) for v in grid}
            best = min(scores, key=scores.get)
            p = _replace(p, **{name: best})
            notes[f"minutes:{name}"] = {str(k): round(v, 4) for k, v in scores.items()}
            log_fn(f"  minuter varv {rnd + 1} {name}: {notes[f'minutes:{name}']} -> {best}")
    # 2) takt: per slag halveringstid + sigma (ML), sedan gemensamma val
    mref = _minutes_ref(players, train, priors, p)

    def rate_fit(pp: M.ModelParams) -> tuple[M.ModelParams, float]:
        hl, sg, pw, fm, total = (dict(pp.rate_half_life), dict(pp.game_sigma), dict(pp.game_var_power),
                                 dict(pp.multiplier), 0.0)
        for s in M.STATS:
            best = None
            for h in (5.0, 10.0, 15.0, 25.0, 40.0, 60.0, 100.0):
                y, mu, ev, ref = _rate_inputs(players, train, priors, pp, s, mref, h)
                s0, b, fam, ll = best_noise(s, y, mu, ev, ref, pp)
                if best is None or ll > best[4]:
                    best = (h, s0, b, fam, ll)
            hl[s], sg[s], pw[s], fm[s] = best[0], best[1], best[2], best[3]
            total += best[4]
        return _replace(pp, rate_half_life=hl, game_sigma=sg, game_var_power=pw, multiplier=fm), total
    p, ll0 = rate_fit(p)
    log_fn(f"  takt: halveringstid {dict(p.rate_half_life)}, s0 {dict(p.game_sigma)}, "
           f"b {dict(p.game_var_power)}, familj {dict(p.multiplier)}, ll {ll0:.1f}")
    notes["rate:base_ll"] = ll0
    for name, alt in (("rate_prev_season_weight", 0.5), ("use_position_groups", False),
                      ("use_home", True), ("use_opponent", True)):
        cand, ll1 = rate_fit(_replace(p, **{name: alt}))
        notes[f"rate:{name}"] = {"current": getattr(p, name), "alt": alt, "ll_current": ll0, "ll_alt": ll1}
        log_fn(f"  takt {name}={alt}: ll {ll1:.1f} mot {ll0:.1f}")
        if ll1 > ll0 + 2.0:   # kräver en verklig förbättring (log-likelihood-skillnad > 2)
            p, ll0 = cand, ll1
    p = _replace(p, latent_corr=fit_latent_corr(players, train, priors, p))
    log_fn(f"  latent korrelation {p.latent_corr}")
    p = _replace(p, minutes_rate_corr=fit_minutes_rate_corr(players, train, priors, p))
    log_fn(f"  korrelation minuter-takt {dict(p.minutes_rate_corr)}")
    return p, notes


# ------------------------------------------------------------- lagkamraters frånvaro (test)
#
# Frånvaromatcher: en målspelarmatch där minst en av lagets ANDRA datasetspelare med
# >= ROTATION_MIN minuter i snitt (hans 10 senaste matcher före matchen, samma regel som
# pipeline.ROTATION_MIN) inte spelade, trots att han tillhörde laget (hans första..sista match för
# laget den säsongen, hela datat - i drift är det skadelistan som säger att han hör till laget och
# saknas). Bara datasetets 6 spelare per lag syns: en frånvarande 7:e man räknas inte, så en del
# "övriga" matcher har i själva verket en frånvaro som modellen inte ser (dokumenterad begränsning).

from bisect import bisect_left as _bisect_left

ROTATION_MIN = 20.0
ROTATION_LAST = 10


def absence_index(players: dict) -> dict[tuple[str, str], list[str]]:
    """(pid, game_id) -> frånvarande rotationslagkamrater (pid), se ovan."""
    info = {}
    by_team: dict[str, set[str]] = {}
    for pid, p in players.items():
        gs = p["games"]
        info[pid] = (M.tenures(gs), {g.game_id for g in gs}, [g.date for g in gs],
                     np.cumsum([0.0] + [g.minutes for g in gs]))
        for g in gs:
            by_team.setdefault(g.team_id, set()).add(pid)
    out: dict[tuple[str, str], list[str]] = {}
    for pid, p in players.items():
        for g in p["games"]:
            ab = []
            for a in sorted(by_team.get(g.team_id, ())):
                if a == pid:
                    continue
                ten, gids, dates, cum = info[a]
                iv = ten.get((g.team_id, M.season_of(g.date)))
                if iv is None or not (iv[0] <= g.date <= iv[1]) or g.game_id in gids:
                    continue
                j = _bisect_left(dates, g.date)          # hans matcher strikt före
                k = min(ROTATION_LAST, j)
                if k and (cum[j] - cum[j - k]) / k >= ROTATION_MIN:
                    ab.append(a)
            if ab:
                out[(pid, g.game_id)] = ab
    return out


def teammate_pairs(players: dict, before: datetime, params: M.ModelParams) -> list[dict]:
    """Ett par (målspelare T, lagkamrat A) per rad, ur matcher STRIKT före `before`: T:s normala
    minuter och takt med respektive utan A (samma definitioner som nba_model.teammate_adjustment,
    utan förlängningen till as_of - vid gränsen vet vi inte om A fortfarande hör till laget).
    Bara par där A hade >= ROTATION_MIN minuter i snitt i med-matcherna, >= min_with med-matcher
    och >= 1 normal utan-match."""
    tp = params.teammate
    G = {pid: [g for g in p["games"] if g.date < before and g.minutes > 0] for pid, p in players.items()}
    by_team: dict[str, set[str]] = {}
    for pid, gs in G.items():
        for g in gs:
            by_team.setdefault(g.team_id, set()).add(pid)
    rows = []
    for t, gs in G.items():
        if len(gs) < M.MIN_GAMES:
            continue
        mins = np.array([g.minutes for g in gs])
        normal = mins >= params.short_frac * float(np.median(mins))
        mates = sorted({a for g in gs for a in by_team.get(g.team_id, ())} - {t})
        for a in mates:
            played = {h.game_id: h for h in G[a]}
            ten = M.tenures(G[a])
            w = np.array([g.game_id in played and played[g.game_id].team_id == g.team_id for g in gs])
            it = np.array([(iv := ten.get((g.team_id, M.season_of(g.date)))) is not None and iv[0] <= g.date <= iv[1]
                           for g in gs])
            wo = it & np.array([g.game_id not in played for g in gs])
            nw, nwo = normal & w, normal & wo
            if w.sum() < tp.min_with or nw.sum() < 2 or nwo.sum() < 1:
                continue
            m_a = float(np.mean([played[g.game_id].minutes for g, x in zip(gs, w) if x]))
            if m_a < ROTATION_MIN:
                continue
            a_, b_ = mins[nw], mins[nwo]
            resid = np.concatenate([a_ - a_.mean(), b_ - b_.mean()])
            s2 = float(np.sum(resid ** 2) / max(len(resid) - 2, 1))
            a_win = G[a][-M.PRIOR_WINDOW_GAMES:]
            a_min = sum(h.minutes for h in a_win)
            row = {"t": t, "a": a, "n_with": int(w.sum()), "n_without": int(wo.sum()), "m_a": m_a,
                   "vol_a": {s: sum(int(getattr(h, s)) for h in a_win) / a_min * m_a for s in M.STATS},
                   "m_t": float(a_.mean()), "d": float(b_.mean() - a_.mean()),
                   "v": max(s2, 1.0) * (1 / len(a_) + 1 / len(b_)), "lr": {}, "xw": {}, "xwo": {}}
            for s in M.STATS:
                xw = float(sum(int(getattr(g, s)) for g, x in zip(gs, w) if x)) + 0.5
                xwo = float(sum(int(getattr(g, s)) for g, x in zip(gs, wo) if x)) + 0.5
                row["lr"][s] = _math.log((xwo / mins[wo].sum()) / (xw / mins[w].sum()))
                row["xw"][s], row["xwo"][s] = xw, xwo
            rows.append(row)
    return rows


def paule_mandel(y: np.ndarray, v: np.ndarray, X: np.ndarray) -> tuple[np.ndarray, float]:
    """Slumpeffektsmodell y_i = X_i b + u_i + e_i, u ~ N(0, tau^2), e_i ~ N(0, v_i): tau^2 löses
    ur sum w_i r_i^2 = k - p (w = 1/(v + tau^2), Paule-Mandel/momentmetoden), b = viktad minsta
    kvadrat. tau^2 = 0 om spridningen inte överstiger urvalsvariansen."""
    k, p = X.shape

    def beta_q(t2: float) -> tuple[np.ndarray, float]:
        w = 1.0 / (v + t2)
        sw = np.sqrt(w)
        b = np.linalg.lstsq(X * sw[:, None], y * sw, rcond=None)[0]
        return b, float(np.sum(w * (y - X @ b) ** 2))
    b0, q0 = beta_q(0.0)
    if q0 <= k - p:
        return b0, 0.0
    hi = float(np.var(y)) * 10 + 1.0
    t2 = brentq(lambda t: beta_q(t)[1] - (k - p), 0.0, hi)
    return beta_q(t2)[0], float(t2)


def fit_teammate_priors(players: dict, before: datetime, params: M.ModelParams,
                        dispersion: dict[str, float]) -> tuple[M.TeammateParams, dict]:
    """Populationspriorerna i TeammateParams ur träningsdelens par (teammate_pairs)."""
    rows = teammate_pairs(players, before, params)
    y = np.array([r["d"] for r in rows])
    v = np.array([r["v"] for r in rows])
    X = np.column_stack([np.ones(len(rows)), [r["m_a"] for r in rows], [r["m_t"] for r in rows]])
    b, t2 = paule_mandel(y, v, X)
    rate_coef, rate_tau2 = {}, {}
    for s in M.STATS:
        ys = np.array([r["lr"][s] for r in rows])
        vs = np.array([dispersion[s] * (1 / r["xw"][s] + 1 / r["xwo"][s]) for r in rows])
        Xs = np.column_stack([np.ones(len(rows)), [r["vol_a"][s] for r in rows]])
        bs, ts = paule_mandel(ys, vs, Xs)
        rate_coef[s], rate_tau2[s] = (round(float(bs[0]), 5), round(float(bs[1]), 5)), round(float(ts), 5)
    tp = _replace(params.teammate, minutes_coef=tuple(round(float(x), 4) for x in b), minutes_tau2=round(t2, 3),
                  rate_coef=rate_coef, rate_tau2=rate_tau2,
                  rate_dispersion={s: round(float(dispersion[s]), 4) for s in M.STATS})
    info = {"pairs": len(rows), "mean_d": float(y.mean()), "minutes_coef": tp.minutes_coef, "minutes_tau2": t2,
            "rate_coef": rate_coef, "rate_tau2": rate_tau2}
    return tp, info


@_dataclass
class TeammateEval:
    """Per (frånvaromål, marknad): utfall, linje och P(över) med ("adj") och utan ("base") justering
    vid varje linjeförskjutning, PIT-gränser, plus minut-CRPS per mål."""
    market: list[str]
    day: list[_date]
    y: list[int]
    line: list[float]
    quantified: list[bool]
    p: dict[str, list[list[float]]]
    pit: dict[str, list[tuple[float, float]]]
    crps_day: list[_date]
    crps_quant: list[bool]
    crps: dict[str, list[float]]
    deltas: list[float]


TM_MODELS = ("adj", "base")


def evaluate_teammates(players: dict, targets: list[Target], priors: PriorsCache, params: M.ModelParams,
                       absences: dict[tuple[str, str], list[str]], base_params: Optional[M.ModelParams] = None,
                       with_base: bool = True) -> TeammateEval:
    """Modellen med och utan teammate_adjustment på EXAKT samma frånvaromål (mål utan frånvaro
    hoppas över). base_params = parametrarna för jämförelsen utan justering (standard samma);
    with_base=False hoppar över jämförelsen (snabbare parameterval - "base" fylls då med "adj")."""
    base_params = base_params or params
    ev = TeammateEval([], [], [], [], [], {m: [] for m in TM_MODELS}, {m: [] for m in TM_MODELS},
                      [], [], {m: [] for m in TM_MODELS}, [])
    for t in targets:
        ab = absences.get((t.pid, t.game.game_id))
        if not ab:
            continue
        hist = players[t.pid]["games"][:t.idx]
        pri = priors.get(t.day, params)
        if pri is None:
            continue
        adj = M.teammate_adjustment(hist, {a: players[a]["games"] for a in ab}, t.ctx.as_of, params,
                                    team_id=t.ctx.team_id)
        pa = M.project_player(hist, t.ctx, pri, params, adjustment=adj)
        pb = M.project_player(hist, t.ctx, pri, base_params) if with_base else pa
        if pa is None or pb is None:
            continue
        games = [g for g in hist if g.date < t.ctx.as_of and g.minutes > 0]
        ma = M._minutes_part(games, t.ctx, pri, params, adj.minutes_delta)
        mb = M._minutes_part(games, t.ctx, pri, base_params) if with_base else ma
        ev.crps_day.append(t.day)
        ev.crps_quant.append(adj.quantified)
        ev.crps["adj"].append(crps_draws(ma.draws, t.game.minutes))
        ev.crps["base"].append(crps_draws(mb.draws, t.game.minutes))
        ev.deltas.append(adj.minutes_delta)
        for mk in M.MARKETS:
            y = market_value(t.game, mk)
            bl = base_line(hist, mk)
            lines = [bl + o for o in LINE_OFFSETS]
            ev.market.append(mk)
            ev.day.append(t.day)
            ev.y.append(y)
            ev.line.append(bl)
            ev.quantified.append(adj.quantified)
            for m, proj in (("adj", pa), ("base", pb)):
                ev.p[m].append([proj.p_over(mk, ln) if ln >= 0.5 else np.nan for ln in lines])
                ev.pit[m].append((proj.cdf(mk, y - 1), proj.cdf(mk, y)))
    return ev


def summarize_teammates(ev: TeammateEval, offsets: tuple[int, ...] = (0,), only: Optional[bool] = None) -> dict:
    """Per marknad: n, log-loss/Brier med och utan justering, skillnaden adj - base +- block-
    bootstrap-SE över speldagar, kalibrering och PIT; "minutes" = minut-CRPS. only = True/False
    begränsar till kvantifierade/okvantifierade mål."""
    mk_arr = np.array(ev.market)
    days = np.array([d.toordinal() for d in ev.day])
    q = np.array(ev.quantified, dtype=bool)
    y_all = np.array(ev.y, dtype=float)
    line = np.array(ev.line)
    P = {m: np.array(ev.p[m], dtype=float) for m in TM_MODELS}
    out: dict = {}
    for mk in list(M.MARKETS) + ["ALL"]:
        sel = (np.ones(len(mk_arr), bool) if mk == "ALL" else mk_arr == mk)
        if only is not None:
            sel = sel & (q == only)
        pv: dict = {m: [] for m in TM_MODELS}
        yv_l, dv_l = [], []
        for oi, off in enumerate(LINE_OFFSETS):
            if off not in offsets:
                continue
            ok = sel & ~np.isnan(P["base"][:, oi])
            yv_l.append((y_all[ok] > line[ok] + off).astype(float))
            dv_l.append(days[ok])
            for m in TM_MODELS:
                pv[m].append(P[m][ok, oi])
        yv, dv = np.concatenate(yv_l), np.concatenate(dv_l)
        pv = {m: np.concatenate(pv[m]) for m in TM_MODELS}
        if not len(yv):
            continue
        r: dict = {"n": int(len(yv)), "n_days": int(len(np.unique(dv)))}
        for m in TM_MODELS:
            r[m] = {"logloss": float(log_loss(pv[m], yv).mean()), "brier": float(brier(pv[m], yv).mean())}
        dl = log_loss(pv["adj"], yv) - log_loss(pv["base"], yv)
        db = brier(pv["adj"], yv) - brier(pv["base"], yv)
        r["d_logloss"], r["se_logloss"] = float(dl.mean()), block_bootstrap_se(dl, dv)
        r["d_brier"], r["se_brier"] = float(db.mean()), block_bootstrap_se(db, dv)
        r["calibration"] = {m: calibration_table(pv[m], yv) for m in TM_MODELS}
        if mk != "ALL":
            idx = np.flatnonzero(sel)
            pit = {m: np.array([ev.pit[m][i] for i in idx]) for m in TM_MODELS}
            r["pit"] = {m: pit_summary(pit[m][:, 0], pit[m][:, 1]) for m in TM_MODELS}
        out[mk] = r
    cq = np.array(ev.crps_quant, dtype=bool)
    csel = np.ones(len(cq), bool) if only is None else cq == only
    if csel.any():
        ca, cb = np.array(ev.crps["adj"])[csel], np.array(ev.crps["base"])[csel]
        cd = np.array([d.toordinal() for d in ev.crps_day])[csel]
        out["minutes"] = {"n": int(csel.sum()), "adj": float(ca.mean()), "base": float(cb.mean()),
                          "d": float((ca - cb).mean()), "se": block_bootstrap_se(ca - cb, cd),
                          "mean_delta": float(np.mean(np.array(ev.deltas)[csel]))}
    return out


def teammate_score(ev: TeammateEval, market: Optional[str] = None) -> tuple[float, float]:
    """(snitt-log-loss vid linjen över alla marknader eller bara `market`, minut-CRPS) med
    justering - urvalskriteriet."""
    P = np.array(ev.p["adj"], dtype=float)[:, LINE_OFFSETS.index(0)]
    yv = (np.array(ev.y) > np.array(ev.line)).astype(float)
    sel = np.ones(len(yv), bool) if market is None else np.array(ev.market) == market
    return float(log_loss(P[sel], yv[sel]).mean()), float(np.mean(ev.crps["adj"]))


def fit_teammate_params(players: dict, train: list[Target], priors: PriorsCache, params: M.ModelParams,
                        absences: dict[tuple[str, str], list[str]], log_fn=print) -> tuple[M.ModelParams, dict]:
    """Skattar TeammateParams på träningsdelen: priorerna ur paren (fit_teammate_priors), sedan
    koordinatvis min_without (log-loss), sedan två varv av minutes_scale (minut-CRPS), rate_scale
    per slag (log-loss på slagets marknad) och use_prior_unquantified (log-loss), sist
    max_total_minutes_delta (minut-CRPS), allt på träningsdelens frånvaromål."""
    split = _day_start_utc(SPLIT_DATE)
    pri = priors.get(SPLIT_DATE, params)
    tp, info = fit_teammate_priors(players, split, params, dict(pri.dispersion))
    log_fn(f"  par: {info['pairs']}, snitt minutskillnad {info['mean_d']:+.2f}, minut-prior {tp.minutes_coef} "
           f"tau2 {tp.minutes_tau2}, takt-prior {dict(tp.rate_coef)} tau2 {dict(tp.rate_tau2)}")
    p = _replace(params, teammate=tp)
    train_ab = [t for t in train if absences.get((t.pid, t.game.game_id))]
    notes: dict = {"priors": info}
    neutral = _replace(p, teammate=_replace(tp, use_prior_unquantified=False, min_without=10 ** 9))
    base = teammate_score(evaluate_teammates(players, train_ab, priors, neutral, absences, with_base=False))
    log_fn(f"  utan justering (neutral): log-loss {base[0]:.5f}, minut-CRPS {base[1]:.4f}")
    notes["neutral"] = base
    # Ordningen spelar roll (priorn för okvantifierade hjälper först när effekten är skalad), så
    # skalorna och priorvalet går två varv.
    scale_steps = (("minutes_scale", [0.25, 0.5, 0.75, 1.0], 1), ("rate_scale", [0.0, 0.25, 0.5, 0.75, 1.0], 0),
                   ("use_prior_unquantified", [False, True], 0))
    steps = ((("min_without", [1, 2, 3, 5, 8], 0),) + scale_steps + scale_steps
             + (("max_total_minutes_delta", [2.0, 4.0, 6.0, 8.0, 12.0], 1),))
    for name, grid, crit in steps:
        if name == "rate_scale":
            # Per slag: slagets egen marknad (pts, reb, ast, fg3m) beror bara på slagets egen skala,
            # så alla fyra väljs ur samma utvärderingar.
            per: dict[str, dict[float, float]] = {s: {} for s in M.STATS}
            for val in grid:
                pp = _replace(p, teammate=_replace(p.teammate, rate_scale={s: val for s in M.STATS}))
                ev = evaluate_teammates(players, train_ab, priors, pp, absences, with_base=False)
                for s in M.STATS:
                    per[s][val] = teammate_score(ev, s)[0]
            best_r = {s: min(per[s], key=per[s].get) for s in M.STATS}
            notes.setdefault(name, []).append({s: {str(k): v for k, v in per[s].items()} for s in M.STATS})
            for s in M.STATS:
                log_fn(f"  rate_scale[{s}]: " + ", ".join(f"{k}: LL {v:.5f}" for k, v in per[s].items())
                       + f" -> {best_r[s]}")
            p = _replace(p, teammate=_replace(p.teammate, rate_scale=best_r))
            continue
        scores = {}
        for val in grid:
            pp = _replace(p, teammate=_replace(p.teammate, **{name: val}))
            scores[val] = teammate_score(evaluate_teammates(players, train_ab, priors, pp, absences, with_base=False))
        best = min(scores, key=lambda k: scores[k][crit])
        notes.setdefault(name, []).append({str(k): v for k, v in scores.items()})
        log_fn(f"  {name}: " + ", ".join(f"{k}: LL {v[0]:.5f} CRPS {v[1]:.4f}" for k, v in scores.items())
               + f" -> {best}")
        p = _replace(p, teammate=_replace(p.teammate, **{name: best}))
    return p, notes
