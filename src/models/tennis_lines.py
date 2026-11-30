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


def build_tennis_line_model(p_serve_a: float, p_serve_b: float, best_of: int, target_prob_a: float,
                            form_sd: float = 0.0) -> TennisLineModel:
    """Kalibrera mot modellens slutliga h2h-sannolikhet (se moduldocstring) och räkna fördelningen.
    `form_sd` > 0 lägger på dagsform (se _build_with_day_form / TOUR_FORM_SD) - i drift alltid
    TOUR_FORM_SD[tur]; 0 = ren i.i.d.-modell (bevisat för jämn, används bara i tester/backtest)."""
    if form_sd > 0.0:
        return _build_with_day_form(p_serve_a, p_serve_b, best_of, target_prob_a, form_sd)
    pa, pb = calibrate_serve_probabilities(p_serve_a, p_serve_b, best_of, target_prob_a)
    return TennisLineModel(distribution=match_outcome_distribution(pa, pb, best_of), p_serve_a=pa, p_serve_b=pb)


# ---------------------------------------------------------------- dagsform (2026-11-30)
# Walk-forward mot ~2 400 riktiga ATP/WTA-matcher (src/backtest/tennis_lines_backtest.py) visade att
# den rena i.i.d.-modellen gör matcherna för JÄMNA: 45.5 % tresetare mot verkliga 34 %, 10.4 games/set
# mot 9.9 - och därmed 1.8-2.7 games för hög total. Orsaken är känd: spelare har dagsform - den som
# har sin dag dominerar hela matchen. Modelleras som en slumpmässig förskjutning x ~ N(0, form_sd) av
# styrkeskillnaden (p_a + x, p_b - x) PER MATCH; fördelningen blir ett viktat snitt över x
# (Gauss-Hermite-kvadratur, 7 noder - exakt för polynom upp till grad 13, mer än nog här), och
# grundskillnaden d kalibreras så att SNITTETS matchvinst fortfarande exakt = h2h-sannolikheten.
#
# UPPMÄTT, inte gissad: form_sd skattad på den äldre halvan av 1 205 ATP- / 1 190 WTA-matcher (walk-
# forward), validerad på den nyare halvan - där förbättrades ALLA strikt korrekta mått: total-bias
# -2.59 -> +0.14 (ATP) / -1.67 -> +0.25 (WTA), RMSE 7.31 -> 6.89 / 5.84 -> 5.61, log-score för
# exakt total 3.279 -> 3.152 / 3.063 -> 3.014, för marginal 3.032 -> 2.868 / 2.966 -> 2.898,
# kalibrering "45 % över" gav 45 % / 49 % (förut 30 % / 27 %). En alternativ rättning (sänka båda
# serve-sannolikheterna) testades först och FÖRKASTADES - den nådde inte bias 0 ens vid orimliga värden.
# Uppdatera: python -m src.backtest.tennis_lines_backtest --tour atp|wta
TOUR_FORM_SD: dict[str, float] = {"atp": 0.0502, "wta": 0.0423}
FORM_NODES: int = 7
FORM_CALIBRATION_ITERATIONS: int = 32     # 2^-32 av intervallet - långt under betydelse


def _form_nodes(form_sd: float) -> list[tuple[float, float]]:
    from numpy.polynomial.hermite_e import hermegauss
    x, w = hermegauss(FORM_NODES)
    w = w / w.sum()
    return [(form_sd * float(xi), float(wi)) for xi, wi in zip(x, w)]


def _clip(p: float) -> float:
    return min(P_SERVE_MAX, max(P_SERVE_MIN, p))


def _build_with_day_form(p_serve_a: float, p_serve_b: float, best_of: int, target_prob_a: float,
                         form_sd: float) -> TennisLineModel:
    nodes = _form_nodes(form_sd)

    def mix_prob(d: float) -> float:
        return sum(w * markov_match_win_probability(_clip(p_serve_a + d + x), _clip(p_serve_b - d - x), best_of)
                   for x, w in nodes)

    lo, hi = -0.9, 0.9          # matchvinsten är monoton i d (varje term är det); klippning håller p giltiga
    for _ in range(FORM_CALIBRATION_ITERATIONS):
        mid = (lo + hi) / 2.0
        lo, hi = (mid, hi) if mix_prob(mid) < target_prob_a else (lo, mid)
    d = (lo + hi) / 2.0
    dist: dict[tuple[int, int, bool], float] = defaultdict(float)
    for x, w in nodes:
        for k, p in match_outcome_distribution(_clip(p_serve_a + d + x), _clip(p_serve_b - d - x), best_of).items():
            dist[k] += w * p
    return TennisLineModel(distribution=dict(dist), p_serve_a=_clip(p_serve_a + d), p_serve_b=_clip(p_serve_b - d))
