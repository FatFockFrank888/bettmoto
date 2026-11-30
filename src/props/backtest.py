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
from scipy.special import betainc, gammaln, pdtr, pdtrc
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


def family_loglik(family: str, y: np.ndarray, mu: np.ndarray, var: np.ndarray) -> float:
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


FAMILIES = ("lognormal", "gamma")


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
                # Gamma-multiplikatorer via Gauss-copula: Cov(Ga, Gb) ~ rho ca cb (approximation;
                # copulans rho och Pearson-korrelationen sammanfaller nästan vid måttlig skevhet).
                ca, cb = np.sqrt(np.expm1(sa ** 2)), np.sqrt(np.expm1(sb ** 2))
                den = float(np.sum(ma * mb * ca * cb))
                rho = float(np.clip(obs / den, -0.99, 0.99)) if den > 0 else 0.0
            c[i, j] = c[j, i] = round(rho, 3)
    return tuple(tuple(float(v) for v in row) for row in c)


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
    return p, notes
