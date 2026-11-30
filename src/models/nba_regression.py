"""Regression mot ligasnittet för lagens ORtg/DRtg (empirisk Bayes, 2026-11-30).

PROBLEMET (hittat i live-torrkörning): modellen tog lagens ORtg/DRtg som RÅA snitt över de senaste
<= 30 matcherna. Tidigt på säsongen (23-25 matcher) är en stor del av spridningen mellan lagen ren
slump - marknaden vet det och drar tidiga siffror mot ligasnittet, modellen gjorde det inte. Följden
var 20-40 procentenheters avvikelse mot marknaden i flera matcher (t.ex. Boston-Dallas 81 % mot 60 %),
som anomali-spärren korrekt stoppade.

METOD (ingen påhittad konstant - styrkan skattas ur ligans EGEN data, alla 30 lag):
    observerat lagsnitt m_t = sann nivå + brus,   Var(brus) = sigma2 / n_t
    sigma2 = poolad varians per match INOM lagen (hur mycket ett lags ORtg varierar match för match)
    tau2   = Var(m_t mellan lagen) - snitt(sigma2 / n_t)   (method of moments, golv 0)
    krympt = liga + k_t * (m_t - liga),   k_t = tau2 / (tau2 + sigma2 / n_t)
k_t går mot 1 när laget spelat många matcher (lita på datan) och mot 0 om spridningen mellan lagen
är ren slump. Görs separat för ORtg och DRtg. Skattas en gång per dag (--mode update-db) ur
STAT-API-data som sparas permanent (nba_game_team_stats), läses billigt i --mode live.

Dokumenterad förenkling: tempo (pace) krymps inte - det är ett betydligt stabilare mått än ratings.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

MIN_TEAMS: int = 20          # färre lag med data -> skattningen är inte meningsfull, spara inget
MIN_GAMES_PER_TEAM: int = 3  # lag med färre matcher räknas inte in i skattningen


@dataclass(frozen=True)
class RegressionParams:
    tau2: float
    sigma2: float

    def shrink_factor(self, n_games: int) -> float:
        if n_games <= 0:
            return 0.0
        denom = self.tau2 + self.sigma2 / n_games
        return self.tau2 / denom if denom > 0 else 0.0

    def shrink(self, team_mean: float, league_mean: float, n_games: int) -> float:
        return league_mean + self.shrink_factor(n_games) * (team_mean - league_mean)


def estimate_params(samples: Sequence[Sequence[float]]) -> RegressionParams | None:
    """samples = ett värde per match och lag, en lista per lag. None om för få lag."""
    teams = [list(s) for s in samples if len(s) >= MIN_GAMES_PER_TEAM]
    if len(teams) < MIN_TEAMS:
        return None
    means = [sum(s) / len(s) for s in teams]
    ss_within = sum(sum((x - m) ** 2 for x in s) for s, m in zip(teams, means))
    dof_within = sum(len(s) - 1 for s in teams)
    sigma2 = ss_within / dof_within
    grand = sum(means) / len(means)
    var_between = sum((m - grand) ** 2 for m in means) / (len(means) - 1)
    noise = sum(sigma2 / len(s) for s in teams) / len(teams)
    return RegressionParams(tau2=max(0.0, var_between - noise), sigma2=sigma2)
