"""Kvantitativ skadejustering för NBA-modellen (2026-11-30, användarens krav: "skadade spelare är
en given parameter").

PROBLEMET MED DEN NAIVA VÄGEN: nba_model.py använder lagets ORtg/DRtg som snitt över de senaste 30
matcherna. En spelare som redan varit borta en del av den tiden finns alltså REDAN delvis inbakad i
snittet - att dra av hela hans effekt igen vore dubbelräkning (värst för långtidsskadade, som då
skulle straffas för en frånvaro som laget redan spelat med i veckor).

METOD (helt på vår egen, riktiga data - inga påhittade spelarvärden eller koefficienter):
  1. Urvalet = exakt samma senaste-30-matcher (STAT-API game_team_stats) som modellen redan räknar
     lagets ORtg/DRtg på. För varje match vet vi ur ESPN:s gamelog om den frånvarande spelaren
     spelade (minuter > 0, för JUST det här laget - trejder hanteras via lag-id per match).
  2. Minsta kvadrat-regression per mått y in {ORtg, DRtg, nettorating, ORtg+DRtg}:
         y_match = a + sum_i b_i * spelade_i
     (flera frånvarande spelare skattas GEMENSAMT, så matcher där två av dem saknades samtidigt
     inte räknas dubbelt). b_i = lagets skillnad med/utan spelare i.
  3. Nästa match spelas utan dem (alla spelade_i = 0) => väntat värde a. Urvalssnittet modellen
     redan använder = a + sum_i b_i * f_i (f_i = andel av urvalet han spelade). Justeringen är därför
         delta = a - urvalssnitt = - sum_i b_i * f_i
     och blir automatiskt ~0 för en spelare som varit borta större delen av urvalet.
  4. Osäkerheten i skattningen förs vidare ÄRLIGT: Var(delta) = f' Cov(b) f (OLS-kovariansen) läggs
     på modellens marginal- och total-varians. Ett osäkert skattat avbräck gör alltså fördelningen
     bredare och drar sannolikheterna mot 50 % - ingen godtycklig krympningskonstant behövs.

NOLL-HALLUCINATION: en ROTATIONSSPELARE (snitt >= 20 min när han spelar) som är borta men som har
spelat nästan alla urvalets matcher (< 3 matcher utan honom) går inte att skatta - ingen data om hur
laget ser ut utan honom. Då returneras matchen som EJ KVANTIFIERBAR och anroparen hoppar över den
(RETURN NULL), istället för att gissa ett avbräck. Spelare under 20 min/match räknas som marginella
(noteras, ingen justering). Day-To-Day / "Out" med väntad återkomst senast matchdagen = osäkert om
han spelar -> riskflagga, ingen justering (vi vet inte vilket utfall som gäller).

Dokumenterade förenklingar: frånvarons effekt på TEMPO (pace) modelleras inte, bara på ratings;
spelare med 1-2 matcher i urvalet (nästan helt borta redan) ger ingen justering (f <= 2/30).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import numpy as np

ROTATION_MINUTES: float = 20.0      # definition av "rotationsspelare" (snittminuter när han spelar)
MIN_GAMES_EACH_SIDE: int = 3        # minst så här många urvalsmatcher både MED och UTAN spelaren
MIN_RESIDUAL_DF: int = 5            # minst så många frihetsgrader kvar i regressionen

ABSENT_STATUSES: frozenset[str] = frozenset({"out", "suspension"})


@dataclass(frozen=True)
class SampleGame:
    day: int                 # ET-datum YYYYMMDD (samma som STAT-API:s `day`)
    ortg: float
    drtg: float


@dataclass(frozen=True)
class InjuredPlayer:
    name: str
    espn_id: str
    status: str              # ESPN:s egen sträng ("Out", "Day-To-Day", "Suspension")
    return_date: Optional[str]


@dataclass
class TeamInjuryAdjustment:
    d_ortg: float = 0.0
    d_drtg: float = 0.0
    var_net: float = 0.0     # varians i (ORtg - DRtg)-justeringen, per 100 possessions
    var_sum: float = 0.0     # varians i (ORtg + DRtg)-justeringen, per 100 possessions
    quantified: list[str] = field(default_factory=list)     # "Namn: -4.1 netto (spelade 22/30)"
    marginal: list[str] = field(default_factory=list)       # under ROTATION_MINUTES
    already_absent: list[str] = field(default_factory=list) # nästan hela urvalet utan honom redan
    unquantified: list[str] = field(default_factory=list)   # rotationsspelare utan data -> hoppa över matchen
    questionable: list[str] = field(default_factory=list)   # osäkert om han spelar -> riskflagga
    # osäkra ROTATIONSspelare (>= ROTATION_MINUTES): marknaden vet sannolikt mer än vi om han spelar
    # -> inget riktigt spel i matchen (bara skuggspel), se main.mode_live_nba
    key_questionable: list[str] = field(default_factory=list)

    @property
    def d_net(self) -> float:
        return self.d_ortg - self.d_drtg


def split_by_availability(
    players: list[InjuredPlayer], game_day: date,
) -> tuple[list[InjuredPlayer], list[InjuredPlayer]]:
    """(säkert borta, osäkra). "Out"/"Suspension" räknas som borta om ESPN:s väntade återkomst
    saknas eller ligger EFTER matchdagen; återkomst senast matchdagen eller "Day-To-Day" = osäker."""
    absent, questionable = [], []
    for p in players:
        status = p.status.strip().lower()
        if status in ABSENT_STATUSES:
            back: Optional[date] = None
            if p.return_date:
                try:
                    back = date.fromisoformat(p.return_date[:10])
                except ValueError:
                    back = None
            (absent if back is None or back > game_day else questionable).append(p)
        elif status:
            questionable.append(p)
    return absent, questionable


def _ols(X: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(koefficienter, kovariansmatris) för y = X b + e med X inkl. intercept-kolumn."""
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    dof = X.shape[0] - X.shape[1]
    sigma2 = float(resid @ resid) / dof
    cov = sigma2 * np.linalg.pinv(X.T @ X)
    return beta, cov


def estimate_team_adjustment(
    sample: list[SampleGame], absent: list[InjuredPlayer],
    played_days: dict[str, set[int]], avg_minutes: dict[str, float],
    prior_var: Optional[dict[str, float]] = None,
) -> TeamInjuryAdjustment:
    """Se moduldocstring. `played_days[espn_id]` = urvalsdagar (ET) spelaren spelade för laget;
    `avg_minutes[espn_id]` = hans snittminuter i de matcher han spelat i säsong. `prior_var`
    ({"ortg","drtg","net","sum"} -> varians): krymper varje spelares skattade effekt mot 0 efter hur
    osäker den är (None = ingen krympning). Variansen för en krympt summa approximeras diagonalt."""
    adj = TeamInjuryAdjustment()
    n = len(sample)
    days = [g.day for g in sample]
    regressors: list[tuple[InjuredPlayer, np.ndarray]] = []
    for p in absent:
        if p.espn_id not in avg_minutes:
            adj.already_absent.append(f"{p.name} (ingen match för laget i säsong)")
            continue
        mins = avg_minutes[p.espn_id]
        x = np.array([1.0 if d in played_days.get(p.espn_id, set()) else 0.0 for d in days])
        n_with, n_without = int(x.sum()), n - int(x.sum())
        if mins < ROTATION_MINUTES:
            adj.marginal.append(f"{p.name} ({mins:.0f} min/match)")
            continue
        if n_with < MIN_GAMES_EACH_SIDE:
            adj.already_absent.append(f"{p.name} (spelade {n_with}/{n} av urvalets matcher)")
            continue
        if n_without < MIN_GAMES_EACH_SIDE:
            adj.unquantified.append(f"{p.name} ({mins:.0f} min/match, bara {n_without} matcher utan honom)")
            continue
        regressors.append((p, x))
    if not regressors:
        return adj
    if n - (len(regressors) + 1) < MIN_RESIDUAL_DF:
        adj.unquantified.extend(f"{p.name} (för litet urval för gemensam skattning)" for p, _ in regressors)
        return adj

    X = np.column_stack([np.ones(n)] + [x for _, x in regressors])
    f = np.array([x.mean() for _, x in regressors])
    o = np.array([g.ortg for g in sample])
    d = np.array([g.drtg for g in sample])
    deltas: dict[str, tuple[float, float]] = {}
    for key, y in (("ortg", o), ("drtg", d), ("net", o - d), ("sum", o + d)):
        beta, cov = _ols(X, y)
        b, cb = beta[1:], cov[1:, 1:]
        tau2 = (prior_var or {}).get(key)
        if tau2 is not None:
            # Krympning mot 0 (normal-normal): k = tau2 / (tau2 + se^2). Live-torrkörning 2026-11-30
            # visade varför: en rå med/utan-skillnad på -14.4 netto ur 9 matcher utan spelaren gav en
            # orimlig justering. Prior-variansen = den UPPMÄTTA sanna spridningen mellan HELA lag
            # (nba_regression) - en enskild spelare antas inte på förhand vara större än så.
            se2 = np.clip(np.diag(cb), 1e-12, None)
            k = tau2 / (tau2 + se2)
            b = k * b
            deltas[key] = (float(-(b @ f)), float(np.sum(f ** 2 * k * se2)))
        else:
            deltas[key] = (float(-(b @ f)), float(f @ cb @ f))
        if key == "net":
            for (p, x), bi in zip(regressors, b):
                adj.quantified.append(f"{p.name}: laget {bi:+.1f} netto/100 med honom "
                                      f"(spelade {int(x.sum())}/{n})")
    adj.d_ortg, adj.d_drtg = deltas["ortg"][0], deltas["drtg"][0]
    adj.var_net, adj.var_sum = deltas["net"][1], deltas["sum"][1]
    return adj
