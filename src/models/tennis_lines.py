"""Tennis: game handicap och total games (FAS: etapp 3 - "sides och totals"). Bygger vidare på
tennis_model.py:s Markov-kedja (poäng -> game -> tiebreak -> set) men räknar EXAKTA fördelningar
över antal games istället för bara vem som vinner.

Varför en egen fördelning och inte en approximation: bookmakerns linjer för total games/game
handicap ligger ofta på gränsen mellan två set-utfall (t.ex. 20.5 games = skillnaden mellan
6-4 6-4 och 6-4 7-5). Normalapproximationer missar den diskreta, kraftigt flerpuckliga formen
(en tresetare ger ~28 games, en tvåsetare ~19) - en exakt dynamisk programmering gör inte det.

Modellens regler (alla verkliga tennisregler, inte förenklingar):
  * Ett set: först till 6 games med 2 games marginal, tiebreak vid 6-6. Tiebreaket räknas som
    ETT game (7-6) - samma konvention som bookmakerns total games/game handicap använder.
  * Serven alternerar game för game genom HELA matchen (även över setgränser): nästa sets förste
    server byts om föregående set hade ett udda antal games (tiebreak = ett game). Vem som servar
    först i matchen är okänt (lottning) -> 50/50-medelvärde över båda möjligheterna.
  * set_win_probability i tennis_model.py antar att A alltid servar först i varje set. I i.i.d.-
    poängmodellen är setsannolikheten teoretiskt oberoende av vem som börjar serva (Newton &
    Keller 2005) - verifierat numeriskt i tests/test_lines_models.py, så matchvinstsannolikheten
    härifrån är EXAKT densamma som markov_match_win_probability.

KALIBRERING MOT H2H-SANNOLIKHETEN (viktig designprincip): bettens h2h-sannolikhet är INTE ren
Markov - den är 65/35-blandningen med underlags-Elo plus trötthetsjustering (predict_tennis_match).
Om games-fördelningen räknades på de råa serve-sannolikheterna skulle handicap/total-marknaderna
motsäga h2h-marknaden för samma match (t.ex. "A vinner 62%" men "A täcker -1.5 games 70%").
Därför förskjuts serve-sannolikheterna med ett gemensamt delta (p_a + d, p_b - d) tills
matchvinstsannolikheten exakt motsvarar modellens slutliga h2h-sannolikhet. Summan p_a + p_b
(som styr hur många games en match tenderar att få - två starka servare ger fler games) bevaras,
bara den RELATIVA styrkan justeras. Alla tre marknaderna blir därmed internt konsistenta.

Kvarstående, dokumenterade förenklingar:
  * Avgörande set i Grand Slams spelas sedan 2022 med 10-poängs tiebreak vid 6-6 - modellen
    använder den vanliga 7-poängs-tiebreaken för alla set (räknas ändå som ett game, så total
    games påverkas inte; bara vem som vinner just det tiebreaket påverkas marginellt).
  * Ingen inom-match-trötthet eller momentum (i.i.d.-poäng) - samma antagande som tennis_model.py.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from src.models.tennis_model import (
    P_SERVE_MAX,
    P_SERVE_MIN,
    game_win_probability,
    markov_match_win_probability,
    tiebreak_win_probability,
)

Side = Literal["a", "b"]
TotalSide = Literal["over", "under"]

CALIBRATION_ITERATIONS: int = 60   # bisektion: 2^-60 av intervallet - långt under float-precision


def _set_terminal(ga: int, gb: int) -> bool:
    return (ga >= 6 and ga - gb >= 2) or (gb >= 6 and gb - ga >= 2) or (ga == 7 and gb == 6) or (ga == 6 and gb == 7)


@lru_cache(maxsize=8192)
def set_score_distribution(p_serve_a: float, p_serve_b: float, a_serves_first: bool) -> tuple[tuple[int, int, float], ...]:
    """Exakt fördelning över ett sets slutställningar (games_a, games_b): 6-0 ... 7-5, 7-6 och
    spegelvända. Summerar till 1. Framåtpropagering av sannolikhetsmassa genom setets tillstånd."""
    hold_a = game_win_probability(p_serve_a)
    hold_b = game_win_probability(p_serve_b)
    finals: dict[tuple[int, int], float] = defaultdict(float)
    states: dict[tuple[int, int], float] = {(0, 0): 1.0}
    while states:
        nxt: dict[tuple[int, int], float] = defaultdict(float)
        for (ga, gb), mass in states.items():
            if ga == 6 and gb == 6:
                # game 13 (index 12, jämnt) servas av setets förste server -> han/hon börjar tiebreaket
                p_tb = tiebreak_win_probability(p_serve_a, p_serve_b, a_serves_first=a_serves_first)
                finals[(7, 6)] += mass * p_tb
                finals[(6, 7)] += mass * (1.0 - p_tb)
                continue
            a_serving = ((ga + gb) % 2 == 0) == a_serves_first
            p_a_game = hold_a if a_serving else 1.0 - hold_b
            for na, nb, p in ((ga + 1, gb, p_a_game), (ga, gb + 1, 1.0 - p_a_game)):
                (finals if _set_terminal(na, nb) else nxt)[(na, nb)] += mass * p
        states = nxt
    return tuple((a, b, p) for (a, b), p in sorted(finals.items()))


def match_outcome_distribution(p_serve_a: float, p_serve_b: float, best_of: int) -> dict[tuple[int, int, bool], float]:
    """Exakt fördelning över (totala games A, totala games B, A vann matchen). Summerar till 1."""
    if best_of not in (3, 5):
        raise ValueError(f"best_of måste vara 3 eller 5, fick {best_of}.")
    sets_to_win = (best_of + 1) // 2
    out: dict[tuple[int, int, bool], float] = defaultdict(float)
    for a_first, weight in ((True, 0.5), (False, 0.5)):
        states: dict[tuple[int, int, bool, int, int], float] = {(0, 0, a_first, 0, 0): weight}
        while states:
            nxt: dict[tuple[int, int, bool, int, int], float] = defaultdict(float)
            for (sa, sb, af, ga, gb), mass in states.items():
                for x, y, p in set_score_distribution(p_serve_a, p_serve_b, af):
                    nsa, nsb = sa + (x > y), sb + (y > x)
                    nga, ngb = ga + x, gb + y
                    next_first = af if (x + y) % 2 == 0 else not af
                    if nsa == sets_to_win or nsb == sets_to_win:
                        out[(nga, ngb, nsa == sets_to_win)] += mass * p
                    else:
                        nxt[(nsa, nsb, next_first, nga, ngb)] += mass * p
            states = nxt
    return dict(out)


def calibrate_serve_probabilities(p_serve_a: float, p_serve_b: float, best_of: int, target_prob_a: float) -> tuple[float, float]:
    """Hittar (p_a + d, p_b - d) så att markov_match_win_probability == target_prob_a (bisektion -
    matchvinstsannolikheten är strikt växande i d). Ligger målet utanför det som serve-gränserna
    [P_SERVE_MIN, P_SERVE_MAX] tillåter, används närmaste gräns (dokumenterat, inte tyst: ett så
    extremt mål ger ändå sannolikheter som filtreras bort av bet_selector:s rimlighetsgränser)."""
    lo = max(P_SERVE_MIN - p_serve_a, p_serve_b - P_SERVE_MAX)
    hi = min(P_SERVE_MAX - p_serve_a, p_serve_b - P_SERVE_MIN)
    if lo > hi:
        return p_serve_a, p_serve_b
    for _ in range(CALIBRATION_ITERATIONS):
        mid = (lo + hi) / 2.0
        if markov_match_win_probability(p_serve_a + mid, p_serve_b - mid, best_of) < target_prob_a:
            lo = mid
        else:
            hi = mid
    d = (lo + hi) / 2.0
    return p_serve_a + d, p_serve_b - d


@dataclass(frozen=True)
class TennisLineModel:
    """Kalibrerad games-fördelning för en match - frågas om sannolikheter för godtyckliga linjer."""
    distribution: dict[tuple[int, int, bool], float]
    p_serve_a: float          # efter kalibrering
    p_serve_b: float

    @property
    def p_match_a(self) -> float:
        return sum(p for (_, _, a_won), p in self.distribution.items() if a_won)

    @property
    def expected_total_games(self) -> float:
        return sum((ga + gb) * p for (ga, gb, _), p in self.distribution.items())

    @property
    def expected_game_margin_a(self) -> float:
        return sum((ga - gb) * p for (ga, gb, _), p in self.distribution.items())

    def handicap_probs(self, side: Side, line: float) -> tuple[float, float]:
        """(P(vinst), P(push)) för spelare `side` med game handicap `line` (täcker om sina games -
        motståndarens games + line > 0; push när exakt 0, bara möjligt på heltalslinjer)."""
        win = push = 0.0
        for (ga, gb, _), p in self.distribution.items():
            diff = (ga - gb) if side == "a" else (gb - ga)
            v = diff + line
            if abs(v) < 1e-9:
                push += p
            elif v > 0:
                win += p
        return win, push

    def total_probs(self, side: TotalSide, line: float) -> tuple[float, float]:
        """(P(vinst), P(push)) för över/under `line` totala games."""
        win = push = 0.0
        for (ga, gb, _), p in self.distribution.items():
            v = (ga + gb) - line
            if abs(v) < 1e-9:
                push += p
            elif (v > 0) == (side == "over"):
                win += p
        return win, push


def build_tennis_line_model(p_serve_a: float, p_serve_b: float, best_of: int, target_prob_a: float) -> TennisLineModel:
    """Kalibrera mot modellens slutliga h2h-sannolikhet (se moduldocstring) och räkna fördelningen."""
    pa, pb = calibrate_serve_probabilities(p_serve_a, p_serve_b, best_of, target_prob_a)
    return TennisLineModel(distribution=match_outcome_distribution(pa, pb, best_of), p_serve_a=pa, p_serve_b=pb)
